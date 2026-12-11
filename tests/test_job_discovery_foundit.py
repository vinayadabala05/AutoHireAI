"""Foundit job search provider, against mocked JSON (never the network)."""

import httpx

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import get_provider_class
from app.job_discovery.providers.foundit import FounditProvider
from app.models.enums import EmploymentType, ExperienceLevel
from tests.job_board_fixtures import assert_contract, html_response, json_response, static

FOUNDIT_PAYLOAD = {
    "jobSearchResponse": {
        "meta": {"paging": {"total": 2, "limit": 15, "start": 0}},
        "data": [
            {
                "jobId": 34561234,
                "title": "Python Backend Developer",
                "companyName": "Initech Solutions",
                "companyId": 778,
                "locations": "Pune, Mumbai",
                "minimumExperience": {"years": 2, "months": 0},
                "maximumExperience": {"years": 5, "months": 0},
                "minimumSalary": {"currency": "INR", "absoluteValue": 800000},
                "maximumSalary": {"currency": "INR", "absoluteValue": 1400000},
                "skills": [{"id": 1, "text": "Python"}, {"id": 2, "text": "FastAPI"}],
                "description": "<p>Build FastAPI services backed by PostgreSQL.</p>",
                "seoJdUrl": "/job/python-backend-developer-initech-solutions-pune-34561234",
                "employmentTypes": ["Full time"],
                "postedAt": 1764892800000,
                "quickApplyJob": True,
                "companyLogoUrl": "https://media.foundit.in/logo/778.png",
            },
            {
                "jobId": 34561235,
                "title": "Fresher Software Engineer",
                "companyName": "Hooli",
                "locations": [{"city": "Chennai"}, {"city": "Remote"}],
                "minimumExperience": {"years": 0},
                "skills": "Java, SQL",
                "jobDescription": "Graduate role.",
                "redirectUrl": "https://hooli.example/careers/555",
                "quickApplyJob": True,
                "createdAt": "2026-12-01T10:00:00Z",
            },
            {"jobId": None, "title": "No company"},
        ],
    }
}


def _provider(transport: httpx.AsyncBaseTransport, **kwargs: object) -> FounditProvider:
    return FounditProvider(
        keywords=["python"],
        locations=["pune"],
        page_delay_seconds=0,
        transport=transport,
        **kwargs,  # type: ignore[arg-type]
    )


def test_registered() -> None:
    assert get_provider_class(JobProviderName.FOUNDIT) is FounditProvider


async def test_parses_jobs() -> None:
    transport = static(json_response(FOUNDIT_PAYLOAD))
    jobs = await _provider(transport).fetch_jobs(JobSearchQuery())

    assert len(jobs) == 2
    initech, hooli = jobs
    for job in jobs:
        assert_contract(job)
        assert job.metadata["board"] == "foundit"

    assert initech.source_url == (
        "https://www.foundit.in/job/python-backend-developer-initech-solutions-pune-34561234"
    )
    assert initech.metadata["easy_apply"] is True
    assert initech.metadata["apply_url"] == initech.source_url
    assert initech.salary_min == 800000 and initech.salary_max == 1400000
    assert initech.currency == "INR"
    assert initech.experience_level is ExperienceLevel.JUNIOR
    assert initech.employment_type is EmploymentType.FULL_TIME
    assert "FastAPI" in initech.requirements

    # An external redirect means it is not a Foundit quick apply.
    assert hooli.metadata["apply_url"] == "https://hooli.example/careers/555"
    assert hooli.metadata["easy_apply"] is False
    assert hooli.location == "Chennai, Remote"
    assert hooli.experience_level is ExperienceLevel.ENTRY
    assert hooli.requirements == ["Java", "SQL"]

    params = transport.requests[0].url.params
    assert transport.requests[0].url.path == "/middleware/jobsearch"
    assert params["query"] == "python" and params["locations"] == "pune"


async def test_custom_site_option() -> None:
    transport = static(json_response({"jobSearchResponse": {"data": []}}))
    await _provider(transport, options={"site": "https://www.foundit.sg"}).fetch_jobs(
        JobSearchQuery()
    )
    assert transport.requests[0].url.host == "www.foundit.sg"


async def test_blocked_returns_empty() -> None:
    transport = static(html_response("<html>cf-challenge</html>", status=403))
    assert await _provider(transport).fetch_jobs(JobSearchQuery()) == []


async def test_unexpected_shape_returns_empty() -> None:
    assert (
        await _provider(static(json_response(["not", "a", "dict"]))).fetch_jobs(JobSearchQuery())
        == []
    )
