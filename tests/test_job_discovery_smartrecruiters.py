"""SmartRecruiters Posting API provider, against mocked JSON (never the network)."""

import httpx

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import get_provider_class
from app.job_discovery.providers.smartrecruiters import SmartRecruitersProvider
from app.models.enums import EmploymentType, ExperienceLevel, JobSource, RemoteType
from tests.job_board_fixtures import RecordingTransport, assert_contract, json_response, static

LIST_PAYLOAD = {
    "offset": 0,
    "limit": 100,
    "totalFound": 2,
    "content": [
        {
            "id": "744000012345678",
            "name": "Senior Python Engineer",
            "uuid": "5d1c-...",
            "refNumber": "REF1234",
            "company": {"identifier": "Acme", "name": "Acme Inc."},
            "releasedDate": "2026-12-01T10:15:30.000Z",
            "location": {
                "city": "Bengaluru",
                "region": "KA",
                "country": "in",
                "remote": False,
                "hybrid": True,
                "fullLocation": "Bengaluru, KA, India",
            },
            "industry": {"id": "computer_software", "label": "Computer Software"},
            "department": {"id": "1", "label": "Engineering"},
            "typeOfEmployment": {"id": "permanent", "label": "Full-time"},
            "experienceLevel": {"id": "mid_senior_level", "label": "Mid-Senior Level"},
            "ref": "https://api.smartrecruiters.com/v1/companies/Acme/postings/744000012345678",
        },
        {
            "id": "744000012345679",
            "name": "Support Intern",
            "company": {"identifier": "Acme", "name": "Acme Inc."},
            "location": {"city": "Remote", "country": "in", "remote": True},
            "typeOfEmployment": {"id": "intern"},
            "experienceLevel": {"id": "internship"},
            "ref": "https://api.smartrecruiters.com/v1/companies/Acme/postings/744000012345679",
        },
    ],
}

DETAIL_PAYLOAD = {
    "id": "744000012345678",
    "name": "Senior Python Engineer",
    "postingUrl": "https://jobs.smartrecruiters.com/Acme/744000012345678-senior-python-engineer",
    "applyUrl": "https://jobs.smartrecruiters.com/Acme/744000012345678-senior-python-engineer?oga=true",
    "jobAd": {
        "sections": {
            "companyDescription": {"title": "Company", "text": "<p>Acme builds rockets.</p>"},
            "jobDescription": {"title": "Job", "text": "<p>Python, Django and AWS services.</p>"},
            "qualifications": {
                "title": "Qualifications",
                "text": "<ul><li>5 years Python</li></ul>",
            },
        }
    },
}


def _router() -> RecordingTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/companies/Acme/postings":
            return json_response(LIST_PAYLOAD)
        if request.url.path.endswith("/744000012345678"):
            return json_response(DETAIL_PAYLOAD)
        if request.url.path.endswith("/744000012345679"):
            return json_response({}, status=404)
        raise AssertionError(f"unexpected {request.url}")

    return RecordingTransport(handle)


def test_registered() -> None:
    assert get_provider_class(JobProviderName.SMARTRECRUITERS) is SmartRecruitersProvider


async def test_fetch_jobs_with_details() -> None:
    transport = _router()
    provider = SmartRecruitersProvider("Acme", page_delay_seconds=0, transport=transport)
    jobs = await provider.fetch_jobs(JobSearchQuery(keywords=["python"]))

    assert len(jobs) == 2
    senior, intern = jobs
    for job in jobs:
        assert_contract(job)
        assert job.metadata["board"] == "smartrecruiters"
        assert job.source is JobSource.COMPANY_SITE

    assert senior.company == "Acme Inc."
    assert senior.source_url == DETAIL_PAYLOAD["postingUrl"]
    assert senior.metadata["apply_url"] == DETAIL_PAYLOAD["applyUrl"]
    assert senior.remote_type is RemoteType.HYBRID
    assert senior.employment_type is EmploymentType.FULL_TIME
    assert senior.experience_level is ExperienceLevel.SENIOR
    assert "Django" in senior.description
    assert senior.requirements == ["5 years Python"]
    assert senior.location == "Bengaluru, KA, India"

    assert intern.source_url == "https://jobs.smartrecruiters.com/Acme/744000012345679"
    assert intern.metadata["apply_url"] == intern.source_url
    assert intern.remote_type is RemoteType.REMOTE
    assert intern.experience_level is ExperienceLevel.INTERN
    assert intern.employment_type is EmploymentType.INTERNSHIP

    assert transport.requests[0].url.params["q"] == "python"


async def test_no_details_option() -> None:
    transport = _router()
    provider = SmartRecruitersProvider(
        "Acme", options={"fetch_details": False}, page_delay_seconds=0, transport=transport
    )
    jobs = await provider.fetch_jobs(JobSearchQuery())
    assert len(jobs) == 2
    assert len(transport.requests) == 1
    assert "q" not in transport.requests[0].url.params


async def test_unknown_company_returns_empty() -> None:
    provider = SmartRecruitersProvider(
        "Nope", page_delay_seconds=0, transport=static(json_response({}, status=404))
    )
    assert await provider.fetch_jobs(JobSearchQuery()) == []
