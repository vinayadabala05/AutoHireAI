"""Unstop opportunity search provider, against mocked JSON (never the network)."""

import httpx

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import get_provider_class
from app.job_discovery.providers.unstop import UnstopProvider
from app.models.enums import EmploymentType, RemoteType
from tests.job_board_fixtures import (
    RecordingTransport,
    assert_contract,
    json_response,
    raising,
    static,
)

UNSTOP_PAYLOAD = {
    "data": {
        "current_page": 1,
        "last_page": 1,
        "per_page": 15,
        "total": 2,
        "data": [
            {
                "id": 1234567,
                "title": "Software Development Engineer - Python",
                "type": "jobs",
                "public_url": "jobs/software-development-engineer-python-acme-1234567",
                "seo_url": "https://unstop.com/jobs/software-development-engineer-python-acme-1234567",
                "organisation": {"id": 99, "name": "Acme Labs"},
                "region": "offline",
                "jobDetail": {
                    "locations": ["Bangalore", "Noida"],
                    "min_salary": 600000,
                    "max_salary": 900000,
                    "timing": "full_time",
                },
                "required_skills": [{"skill_name": "Python"}, {"skill_name": "SQL"}],
                "details": "<p>Work on Python services and SQL data models.</p>",
                "start_date": "2026-12-01T09:00:00+05:30",
                "updated_at": "2026-12-02T09:00:00+05:30",
                "logoUrl2": "https://d8it4huxumps7.cloudfront.net/images/acme.png",
            },
            {
                "id": 1234568,
                "title": "Backend Intern",
                "public_url": "internships/backend-intern-globex-1234568",
                "organisation": {"name": "Globex"},
                "region": "online",
                "jobDetail": {"type": "internship"},
                "required_skills": ["Node.js"],
                "quick_apply": True,
            },
            {"id": 3, "title": "No org"},
        ],
    }
}


def _provider(transport: httpx.AsyncBaseTransport, **kwargs: object) -> UnstopProvider:
    return UnstopProvider(
        keywords=["python"],
        page_delay_seconds=0,
        transport=transport,
        **kwargs,  # type: ignore[arg-type]
    )


def test_registered() -> None:
    assert get_provider_class(JobProviderName.UNSTOP) is UnstopProvider


async def test_parses_opportunities() -> None:
    transport = static(json_response(UNSTOP_PAYLOAD))
    jobs = await _provider(transport).fetch_jobs(JobSearchQuery())

    assert len(jobs) == 2
    acme, globex = jobs
    for job in jobs:
        assert_contract(job)
        assert job.metadata["board"] == "unstop"

    assert acme.company == "Acme Labs"
    assert acme.source_url.startswith("https://unstop.com/jobs/software-development")
    assert acme.metadata["apply_url"] == acme.source_url
    assert acme.location == "Bangalore, Noida"
    assert acme.salary_min == 600000 and acme.currency == "INR"
    assert acme.employment_type is EmploymentType.FULL_TIME
    assert acme.requirements == ["Python", "SQL"]
    assert acme.posted_date is not None

    assert globex.source_url == "https://unstop.com/internships/backend-intern-globex-1234568"
    assert globex.remote_type is RemoteType.REMOTE
    assert globex.employment_type is EmploymentType.INTERNSHIP
    assert globex.metadata["easy_apply"] is True

    params = transport.requests[0].url.params
    assert params["opportunity"] == "jobs"
    assert params["searchTerm"] == "python"
    assert params["oppstatus"] == "open"


async def test_stops_at_last_page() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        payload = {"data": {**UNSTOP_PAYLOAD["data"], "last_page": 2}}
        return json_response(payload)

    transport = RecordingTransport(handle)
    await _provider(transport, max_pages=5).fetch_jobs(JobSearchQuery(limit=100))
    assert len(transport.requests) == 2


async def test_server_error_returns_empty() -> None:
    assert await _provider(static(json_response({}, status=500))).fetch_jobs(JobSearchQuery()) == []


async def test_network_error_returns_empty() -> None:
    assert await _provider(raising(httpx.ConnectError("x"))).fetch_jobs(JobSearchQuery()) == []
