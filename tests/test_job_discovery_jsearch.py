"""JSearch (RapidAPI, Google for Jobs) provider, against mocked JSON (never the network)."""

from pathlib import Path

import httpx
import pytest

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import get_provider_class
from app.job_discovery.providers.jsearch import JSearchProvider, board_for_publisher
from app.models.enums import EmploymentType, JobSource, RemoteType
from tests.job_board_fixtures import assert_contract, json_response, static


def _job(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "job_id": "abc123==",
        "employer_name": "Acme Corp",
        "employer_logo": "https://logo.example/acme.png",
        "employer_website": "https://acme.example",
        "job_publisher": "LinkedIn",
        "job_employment_type": "FULLTIME",
        "job_title": "Senior Python Engineer",
        "job_apply_link": "https://www.linkedin.com/jobs/view/4012345678",
        "job_apply_is_direct": False,
        "apply_options": [
            {
                "publisher": "LinkedIn",
                "apply_link": "https://www.linkedin.com/jobs/view/4012345678",
                "is_direct": False,
            },
            {
                "publisher": "Acme Careers",
                "apply_link": "https://careers.acme.example/jobs/42",
                "is_direct": True,
            },
        ],
        "job_description": "We use Python, FastAPI and Kubernetes. Hybrid in Bengaluru.",
        "job_is_remote": False,
        "job_posted_at_timestamp": 1764892800,
        "job_posted_at_datetime_utc": "2025-12-05T00:00:00.000Z",
        "job_location": "Bengaluru, Karnataka, India",
        "job_city": "Bengaluru",
        "job_state": "Karnataka",
        "job_country": "IN",
        "job_google_link": "https://www.google.com/search?q=jobs&ibp=htl;jobs#htidocid=abc",
        "job_min_salary": None,
        "job_max_salary": None,
        "job_salary_currency": None,
        "job_salary_period": None,
        "job_highlights": {"Qualifications": ["5+ years Python", "AWS"]},
    }
    base.update(overrides)
    return base


JSEARCH_PAYLOAD = {
    "status": "OK",
    "request_id": "req-1",
    "parameters": {"query": "python developer in Bengaluru", "page": 1, "num_pages": 1},
    "data": [
        _job(),
        _job(
            job_id="indeed1",
            employer_name="Globex",
            job_publisher="Indeed",
            job_title="Backend Developer",
            job_apply_link="https://in.indeed.com/viewjob?jk=1234abcd",
            apply_options=[],
            job_is_remote=True,
            job_employment_type="CONTRACTOR",
            job_min_salary=50,
            job_max_salary=60,
            job_salary_currency="USD",
            job_salary_period="HOUR",
        ),
        _job(
            job_id="gd1",
            employer_name="Initech",
            job_publisher="Glassdoor",
            job_title="Data Engineer",
            job_apply_link="https://www.glassdoor.co.in/job-listing/data-engineer-JV_123.htm",
            apply_options=[],
        ),
        _job(
            job_id="zr1",
            employer_name="Umbrella",
            job_publisher="ZipRecruiter",
            job_title="Platform Engineer",
            job_apply_link="https://www.ziprecruiter.com/c/Umbrella/Job/Platform-Engineer/-in-Austin",
            apply_options=[],
        ),
        _job(
            job_id="direct1",
            employer_name="Hooli",
            job_publisher="Hooli Careers",
            job_title="SRE",
            job_apply_link="https://careers.hooli.example/sre",
            job_apply_is_direct=True,
            apply_options=[],
        ),
        _job(job_title=None),
    ],
}


@pytest.fixture(autouse=True)
def _no_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # no stray .env with a real key
    monkeypatch.delenv("JSEARCH_API_KEY", raising=False)


def _provider(transport: httpx.AsyncBaseTransport, **kwargs: object) -> JSearchProvider:
    return JSearchProvider(
        keywords=["python developer"],
        locations=["Bengaluru"],
        page_delay_seconds=0,
        transport=transport,
        **kwargs,  # type: ignore[arg-type]
    )


def test_registered() -> None:
    assert get_provider_class(JobProviderName.JSEARCH) is JSearchProvider


@pytest.mark.parametrize(
    ("publisher", "employer", "direct", "board"),
    [
        ("LinkedIn", "Acme", False, "linkedin"),
        ("Indeed", "Acme", False, "indeed"),
        ("Glassdoor", "Acme", False, "glassdoor"),
        ("ZipRecruiter", "Acme", False, "ziprecruiter"),
        ("Naukri.com", "Acme", False, "naukri"),
        ("Acme Careers", "Acme", False, "company_site"),
        ("Some Job Site", "Acme", True, "company_site"),
        ("Jooble", "Acme", False, "other"),
        (None, "Acme", False, "other"),
    ],
)
def test_board_for_publisher(
    publisher: str | None, employer: str, direct: bool, board: str
) -> None:
    assert board_for_publisher(publisher, employer, direct) == board


async def test_missing_api_key_skips_without_requests() -> None:
    transport = static(json_response(JSEARCH_PAYLOAD))
    assert await _provider(transport).fetch_jobs(JobSearchQuery()) == []
    assert transport.requests == []


async def test_parses_publishers_and_direct_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JSEARCH_API_KEY", "test-key")
    transport = static(json_response(JSEARCH_PAYLOAD))
    jobs = await _provider(transport, options={"country": "in", "date_posted": "week"}).fetch_jobs(
        JobSearchQuery()
    )

    assert len(jobs) == 5
    by_company = {j.company: j for j in jobs}
    for job in jobs:
        assert_contract(job)

    acme = by_company["Acme Corp"]
    assert acme.metadata["board"] == "linkedin"
    assert acme.source is JobSource.LINKEDIN
    assert acme.source_url == "https://www.linkedin.com/jobs/view/4012345678"
    assert acme.metadata["apply_url"] == "https://careers.acme.example/jobs/42"
    assert acme.employment_type is EmploymentType.FULL_TIME
    assert acme.remote_type is RemoteType.HYBRID
    assert acme.requirements == ["5+ years Python", "AWS"]

    globex = by_company["Globex"]
    assert globex.metadata["board"] == "indeed"
    assert globex.source is JobSource.INDEED
    assert globex.metadata["apply_url"] == "https://in.indeed.com/viewjob?jk=1234abcd"
    assert globex.remote_type is RemoteType.REMOTE
    assert globex.salary_min == 50 * 2080 and globex.currency == "USD"
    assert globex.employment_type is EmploymentType.CONTRACT

    assert by_company["Initech"].metadata["board"] == "glassdoor"
    assert by_company["Initech"].source is JobSource.GLASSDOOR
    assert by_company["Umbrella"].metadata["board"] == "ziprecruiter"
    hooli = by_company["Hooli"]
    assert hooli.metadata["board"] == "company_site"
    assert hooli.source is JobSource.COMPANY_SITE

    request = transport.requests[0]
    assert request.headers["x-rapidapi-key"] == "test-key"
    assert request.headers["x-rapidapi-host"] == "jsearch.p.rapidapi.com"
    assert request.url.params["query"] == "python developer in Bengaluru"
    assert request.url.params["country"] == "in"
    assert request.url.params["date_posted"] == "week"


async def test_explicit_api_key_and_empty_data_stops_paging() -> None:
    transport = static(json_response({"status": "OK", "data": []}))
    provider = JSearchProvider(
        api_key="k", keywords=["go"], page_delay_seconds=0, transport=transport, max_pages=3
    )
    assert await provider.fetch_jobs(JobSearchQuery()) == []
    assert len(transport.requests) == 1
    assert transport.requests[0].url.params["query"] == "go"


async def test_quota_exceeded_returns_empty() -> None:
    transport = static(json_response({"message": "You have exceeded the quota"}, status=429))
    provider = JSearchProvider(
        api_key="k", keywords=["go"], page_delay_seconds=0, transport=transport
    )
    assert await provider.fetch_jobs(JobSearchQuery()) == []


async def test_bad_key_returns_empty() -> None:
    transport = static(json_response({"message": "Invalid API key"}, status=403))
    provider = JSearchProvider(
        api_key="k", keywords=["go"], page_delay_seconds=0, transport=transport
    )
    assert await provider.fetch_jobs(JobSearchQuery()) == []
