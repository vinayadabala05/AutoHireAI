"""Adzuna API provider, against mocked JSON (never the network)."""

from pathlib import Path

import httpx
import pytest

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.adzuna import AdzunaProvider
from app.job_discovery.providers.base import get_provider_class
from app.models.enums import EmploymentType
from tests.job_board_fixtures import assert_contract, json_response, static

ADZUNA_PAYLOAD = {
    "__CLASS__": "Adzuna::API::Response::JobSearchResults",
    "count": 2,
    "mean": 1200000,
    "results": [
        {
            "__CLASS__": "Adzuna::API::Response::Job",
            "id": "4987654321",
            "title": "<strong>Python</strong> Developer",
            "company": {"__CLASS__": "Adzuna::API::Response::Company", "display_name": "Acme"},
            "location": {
                "__CLASS__": "Adzuna::API::Response::Location",
                "display_name": "Bangalore, Karnataka",
                "area": ["India", "Karnataka", "Bangalore"],
            },
            "description": "Python developer to build Django apps on AWS...",
            "redirect_url": "https://www.adzuna.in/land/ad/4987654321?se=abc&utm_medium=api",
            "created": "2026-12-03T08:15:00Z",
            "salary_min": 900000,
            "salary_max": 1500000,
            "salary_is_predicted": "0",
            "contract_time": "full_time",
            "category": {"label": "IT Jobs", "tag": "it-jobs"},
        },
        {
            "id": "4987654322",
            "title": "Junior Backend Engineer",
            "company": {"display_name": "Globex"},
            "location": {"display_name": "Pune"},
            "description": "Node.js",
            "redirect_url": "https://www.adzuna.in/land/ad/4987654322",
            "created": "2026-12-04T08:15:00Z",
        },
        {"id": "x", "title": "Missing company"},
    ],
}


@pytest.fixture(autouse=True)
def _no_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADZUNA_APP_ID", raising=False)
    monkeypatch.delenv("ADZUNA_APP_KEY", raising=False)


def _provider(transport: httpx.AsyncBaseTransport, **kwargs: object) -> AdzunaProvider:
    return AdzunaProvider(
        keywords=["python"],
        locations=["bangalore"],
        page_delay_seconds=0,
        transport=transport,
        **kwargs,  # type: ignore[arg-type]
    )


def test_registered() -> None:
    assert get_provider_class(JobProviderName.ADZUNA) is AdzunaProvider


async def test_missing_keys_skip_without_requests() -> None:
    transport = static(json_response(ADZUNA_PAYLOAD))
    assert await _provider(transport).fetch_jobs(JobSearchQuery()) == []
    assert transport.requests == []


async def test_parses_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADZUNA_APP_ID", "id1")
    monkeypatch.setenv("ADZUNA_APP_KEY", "key1")
    transport = static(json_response(ADZUNA_PAYLOAD))
    jobs = await _provider(transport, options={"max_days_old": 7}).fetch_jobs(JobSearchQuery())

    assert len(jobs) == 2
    acme, globex = jobs
    for job in jobs:
        assert_contract(job)
        assert job.metadata["board"] == "adzuna"
    assert acme.title == "Python Developer"
    assert acme.metadata["apply_url"] == acme.source_url
    assert acme.salary_min == 900000 and acme.currency == "INR"
    assert acme.metadata["salary_is_predicted"] is False
    assert acme.employment_type is EmploymentType.FULL_TIME
    assert globex.currency is None

    request = transport.requests[0]
    assert request.url.path == "/v1/api/jobs/in/search/1"
    assert request.url.params["app_id"] == "id1"
    assert request.url.params["what"] == "python"
    assert request.url.params["where"] == "bangalore"
    assert request.url.params["max_days_old"] == "7"


async def test_country_option_and_explicit_keys() -> None:
    transport = static(json_response({"results": []}))
    provider = AdzunaProvider(
        app_id="a",
        app_key="b",
        keywords=["python"],
        options={"country": "GB"},
        page_delay_seconds=0,
        transport=transport,
    )
    assert await provider.fetch_jobs(JobSearchQuery()) == []
    assert transport.requests[0].url.path == "/v1/api/jobs/gb/search/1"


async def test_auth_error_returns_empty() -> None:
    transport = static(json_response({"exception": "AUTH_FAIL"}, status=401))
    provider = AdzunaProvider(
        app_id="a", app_key="b", keywords=["x"], page_delay_seconds=0, transport=transport
    )
    assert await provider.fetch_jobs(JobSearchQuery()) == []
