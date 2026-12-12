"""Real-run problems: missing descriptions, LinkedIn throttling, the work-type filter."""

import httpx
import pytest
import yaml

import app.api.autopilot as autopilot_api
from app.autopilot.catalog import NO_DESCRIPTION_REASON, entry_from_job
from app.job_discovery.models import DiscoveredJob, JobSearchQuery
from app.job_discovery.providers import search_base
from app.job_discovery.providers.linkedin import LinkedInProvider
from app.models.enums import JobSource
from tests.test_dashboard_api import PROFILE, env  # noqa: F401  (fixture)

LONG = (
    "We build Python and FastAPI services on PostgreSQL. You will design REST APIs, "
    "write tests, review code and ship features with a small team. Freshers with "
    "strong Python projects are welcome; Docker and AWS are a plus. "
) * 3


def _linkedin_job(description: str = "") -> DiscoveredJob:
    return DiscoveredJob(
        title="Associate Software Engineer",
        company="Franklin Templeton",
        location="Hyderabad, Telangana, India",
        description=description,
        source=JobSource.LINKEDIN,
        source_url="https://www.linkedin.com/jobs/view/4242",
        metadata={"board": "linkedin", "apply_url": "https://x", "linkedin_id": "4242"},
    )


def _add(catalog, job: DiscoveredJob) -> str:
    entry = entry_from_job(job, score=64, decision="apply", reasons=[])
    catalog.upsert([entry])
    return entry.id


def test_job_without_description_is_never_marked_apply(env) -> None:  # noqa: F811
    client = env[0]
    client.get("/api/v1/jobs")  # builds the service
    service = autopilot_api._service
    entry = service._catalog_entry(_linkedin_job(""))
    assert entry.decision == "review"
    assert entry.reasons[0] == NO_DESCRIPTION_REASON
    assert NO_DESCRIPTION_REASON not in service._catalog_entry(_linkedin_job(LONG)).reasons


def test_tailor_fetches_a_missing_description_first(env, monkeypatch) -> None:  # noqa: F811
    client, _cfg, _path, _profile, catalog, _nk = env
    job_id = _add(catalog, _linkedin_job(""))
    calls: list[str] = []

    async def fake_refetch(job, provider=None):
        calls.append(job.metadata["linkedin_id"])
        return job.model_copy(update={"description": LONG, "skills": ["Python", "FastAPI"]})

    monkeypatch.setattr("app.job_discovery.providers.linkedin.refetch_description", fake_refetch)
    response = client.post(f"/api/v1/jobs/{job_id}/tailor")
    assert response.status_code == 200, response.text
    assert calls == ["4242"]
    stored = catalog.get(job_id)
    assert stored is not None and len(stored.job["description"]) > 200
    assert NO_DESCRIPTION_REASON not in stored.reasons


def test_tailor_refuses_when_description_never_arrives(env, monkeypatch) -> None:  # noqa: F811
    client, _cfg, _path, _profile, catalog, _nk = env
    job_id = _add(catalog, _linkedin_job(""))

    async def nothing(job, provider=None):
        return None

    monkeypatch.setattr("app.job_discovery.providers.linkedin.refetch_description", nothing)
    response = client.post(f"/api/v1/jobs/{job_id}/tailor")
    assert response.status_code == 422
    assert "didn't send the description" in response.json()["detail"]
    assert catalog.get(job_id).decision == "review"


def test_work_type_setting(env) -> None:  # noqa: F811
    client, _cfg, cfg_path, *_ = env
    assert client.get("/api/v1/settings").json()["work_type"] == "any"
    assert client.put("/api/v1/settings", json={"work_type": "remote"}).status_code == 200
    assert client.get("/api/v1/settings").json()["work_type"] == "remote"
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["filters"]["base"]["work_arrangement"] == "remote"
    assert client.put("/api/v1/settings", json={"work_type": "any"}).status_code == 200
    assert client.get("/api/v1/settings").json()["work_type"] == "any"
    assert client.put("/api/v1/settings", json={"work_type": "moon"}).status_code == 422


def _search_page() -> str:
    return (
        '<li><div class="base-card" data-entity-urn="urn:li:jobPosting:77">'
        '<h3 class="base-search-card__title">Python Developer</h3>'
        '<h4 class="base-search-card__subtitle"><a>Acme</a></h4>'
        '<span class="job-search-card__location">Hyderabad</span></div></li>'
    )


async def test_rate_limited_requests_wait_and_retry(monkeypatch) -> None:
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(search_base.asyncio, "sleep", fake_sleep)
    answers = iter(
        [
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(429),
            httpx.Response(200, text=_search_page()),
        ]
    )
    transport = httpx.MockTransport(lambda request: next(answers))
    provider = LinkedInProvider(
        keywords=["python"],
        locations=["Hyderabad"],
        page_delay_seconds=0.5,
        max_pages=1,
        options={"fetch_details": False},
        transport=transport,
    )
    response = await provider._request("GET", "https://www.linkedin.com/x")
    assert response.status_code == 200
    rate_waits = [w for w in waits if w >= 1]
    assert rate_waits == [7.0, search_base.RATE_LIMIT_WAITS_SECONDS[1]]


async def test_rate_limit_gives_up_after_retries(monkeypatch) -> None:
    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(search_base.asyncio, "sleep", fake_sleep)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429)

    provider = LinkedInProvider(
        keywords=["python"], page_delay_seconds=0.5, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(search_base.BlockedError):
        await provider._request("GET", "https://www.linkedin.com/x")
    assert len(calls) == 1 + len(search_base.RATE_LIMIT_WAITS_SECONDS)
    assert await provider.fetch_jobs(JobSearchQuery()) == []


# --------------------------------------------------------------------------- sample profile


def _sample_profile():
    from app.autopilot.profile_check import EXAMPLE_PROFILE
    from app.autopilot.profile_file import profile_from_dict

    return profile_from_dict(yaml.safe_load(EXAMPLE_PROFILE.read_text(encoding="utf-8")))


def test_sample_profile_is_detected() -> None:
    from app.autopilot.profile_check import ProfileNotReadyError, require_real_profile
    from app.autopilot.profile_check import sample_data_problems as problems
    from app.autopilot.profile_file import profile_from_dict

    found = " ".join(problems(_sample_profile()))
    for text in ("Your Name", "Example Corp", "Example University", "AutoHire AI", "your-handle"):
        assert text in found
    with pytest.raises(ProfileNotReadyError):
        require_real_profile(_sample_profile())
    assert problems(profile_from_dict(PROFILE)) == []


def test_tailor_refuses_sample_profile(env) -> None:  # noqa: F811
    client, _cfg, _path, profile_path, catalog, _nk = env
    data = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    data["experience"][0]["company_name"] = "Example Corp"
    data["experience"][0]["description"] = "Built and ran the order-processing backend."
    client.put("/api/v1/profile", json={"yaml": yaml.safe_dump(data)})
    profile = client.get("/api/v1/profile").json()
    assert any("Example Corp" in p for p in profile["sample_problems"])
    job_id = _add(catalog, _linkedin_job(LONG))
    response = client.post(f"/api/v1/jobs/{job_id}/tailor")
    assert response.status_code == 422
    assert "sample data" in response.json()["detail"]


def test_old_entries_without_description_are_not_apply(env) -> None:  # noqa: F811
    catalog = env[4]
    job_id = _add(catalog, _linkedin_job(""))  # saved as "apply", like before the fix
    row = next(r for r in catalog.list() if r["id"] == job_id)
    assert row["decision"] == "review" and row["ats_score"] is None
    assert catalog.detail(job_id)["decision"] == "review"
