"""Workday CXS career-site provider, against mocked JSON (never the network)."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import get_provider_class
from app.job_discovery.providers.workday import WorkdayProvider, WorkdaySite, parse_posted_on
from app.models.enums import EmploymentType, JobSource, RemoteType
from tests.job_board_fixtures import RecordingTransport, assert_contract, json_response, static

SITE_URL = "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers"

LIST_PAYLOAD = {
    "total": 2,
    "jobPostings": [
        {
            "title": "Senior Software Engineer, Python",
            "externalPath": "/job/Bangalore-India/Senior-Software-Engineer--Python_JR1001",
            "locationsText": "Bangalore, India",
            "postedOn": "Posted 3 Days Ago",
            "bulletFields": ["JR1001"],
        },
        {
            "title": "Backend Engineer",
            "externalPath": "/job/Remote-India/Backend-Engineer_JR1002",
            "locationsText": "2 Locations",
            "postedOn": "Posted Today",
            "bulletFields": ["JR1002"],
        },
    ],
    "facets": [],
}

DETAIL_PAYLOAD = {
    "jobPostingInfo": {
        "id": "abc",
        "title": "Senior Software Engineer, Python",
        "jobDescription": "<p>Build services in <b>Python</b> and Go on Kubernetes.</p>",
        "location": "Bangalore, India",
        "postedOn": "Posted 3 Days Ago",
        "startDate": "2026-12-07",
        "timeType": "Full time",
        "jobReqId": "JR1001",
        "remoteType": "Hybrid",
        "externalUrl": "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Bangalore-India/Senior-Software-Engineer--Python_JR1001",
    },
    "hiringOrganization": {"name": "Acme Corporation", "url": ""},
}


@pytest.mark.parametrize(
    ("url", "host", "tenant", "site", "public_base"),
    [
        (
            "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
            "nvidia.wd5.myworkdayjobs.com",
            "nvidia",
            "NVIDIAExternalCareerSite",
            "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
        ),
        (
            "https://acme.wd1.myworkdayjobs.com/en-US/Acme_Jobs/details/Foo_JR1",
            "acme.wd1.myworkdayjobs.com",
            "acme",
            "Acme_Jobs",
            "https://acme.wd1.myworkdayjobs.com/Acme_Jobs",
        ),
        (
            "acme.wd3.myworkdayjobs.com/wday/cxs/acme/External/jobs",
            "acme.wd3.myworkdayjobs.com",
            "acme",
            "External",
            "https://acme.wd3.myworkdayjobs.com/External",
        ),
        (
            "https://wd3.myworkdaysite.com/recruiting/globex/GlobexCareers",
            "wd3.myworkdaysite.com",
            "globex",
            "GlobexCareers",
            "https://wd3.myworkdaysite.com/recruiting/globex/GlobexCareers",
        ),
    ],
)
def test_site_parsing(url: str, host: str, tenant: str, site: str, public_base: str) -> None:
    parsed = WorkdaySite(url)
    assert (parsed.host, parsed.tenant, parsed.site) == (host, tenant, site)
    assert parsed.api_base == f"https://{host}/wday/cxs/{tenant}/{site}"
    assert parsed.public_base == public_base


@pytest.mark.parametrize(
    "url", ["https://example.com/careers", "https://acme.wd5.myworkdayjobs.com/"]
)
def test_site_parsing_rejects_non_workday(url: str) -> None:
    with pytest.raises(ValueError):
        WorkdaySite(url)


def test_parse_posted_on() -> None:
    now = datetime(2026, 12, 10, tzinfo=UTC)
    assert parse_posted_on("Posted Today", now) == now
    assert parse_posted_on("Posted Yesterday", now) == now - timedelta(days=1)
    assert parse_posted_on("Posted 30+ Days Ago", now) == now - timedelta(days=30)
    assert parse_posted_on("whenever", now) is None
    assert parse_posted_on(None, now) is None


def test_registered() -> None:
    assert get_provider_class(JobProviderName.WORKDAY) is WorkdayProvider


def _router() -> RecordingTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/wday/cxs/acme/AcmeCareers/jobs":
            return json_response(LIST_PAYLOAD)
        if request.url.path.endswith("_JR1001"):
            return json_response(DETAIL_PAYLOAD)
        if request.url.path.endswith("_JR1002"):
            return json_response({}, status=500)  # detail failure keeps list data
        raise AssertionError(f"unexpected {request.method} {request.url}")

    return RecordingTransport(handle)


async def test_fetch_jobs_lists_and_enriches() -> None:
    transport = _router()
    provider = WorkdayProvider(SITE_URL, page_delay_seconds=0, transport=transport)
    jobs = await provider.fetch_jobs(JobSearchQuery(keywords=["python"]))

    assert len(jobs) == 2
    senior, backend = jobs
    for job in jobs:
        assert_contract(job)
        assert job.metadata["board"] == "workday"
        assert job.source is JobSource.COMPANY_SITE

    assert senior.company == "Acme Corporation"
    assert senior.source_url.endswith("Senior-Software-Engineer--Python_JR1001")
    assert senior.metadata["apply_url"] == senior.source_url + "/apply"
    assert senior.employment_type is EmploymentType.FULL_TIME
    assert senior.remote_type is RemoteType.HYBRID
    assert "Python" in senior.skills
    assert senior.metadata["workday_req_id"] == "JR1001"
    assert senior.posted_date is not None and senior.posted_date.day == 7

    assert backend.company == "Acme"  # tenant fallback when the detail call failed
    assert backend.source_url == (
        "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote-India/Backend-Engineer_JR1002"
    )
    assert backend.posted_date is not None

    body = json.loads(transport.requests[0].content)
    assert body == {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "python"}


async def test_company_name_override_and_no_details() -> None:
    transport = _router()
    provider = WorkdayProvider(
        SITE_URL,
        company_name="Acme Inc",
        options={"fetch_details": False},
        page_delay_seconds=0,
        transport=transport,
    )
    jobs = await provider.fetch_jobs(JobSearchQuery())
    assert {j.company for j in jobs} == {"Acme Inc"}
    assert len(transport.requests) == 1


async def test_paginates_by_offset_up_to_page_cap() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        offset = json.loads(request.content)["offset"]
        postings = [
            {"title": f"Engineer {offset + i}", "externalPath": f"/job/x/E_{offset + i}"}
            for i in range(20)
        ]
        return json_response({"total": 500, "jobPostings": postings})

    transport = RecordingTransport(handle)
    provider = WorkdayProvider(
        SITE_URL,
        max_pages=2,
        options={"fetch_details": False},
        page_delay_seconds=0,
        transport=transport,
    )
    jobs = await provider.fetch_jobs(JobSearchQuery(limit=100))
    assert len(jobs) == 40
    assert [json.loads(r.content)["offset"] for r in transport.requests] == [0, 20]


async def test_bad_url_returns_empty() -> None:
    provider = WorkdayProvider("https://example.com/jobs", page_delay_seconds=0)
    assert await provider.fetch_jobs(JobSearchQuery()) == []


async def test_http_error_returns_empty() -> None:
    provider = WorkdayProvider(
        SITE_URL, page_delay_seconds=0, transport=static(json_response({}, status=422))
    )
    assert await provider.fetch_jobs(JobSearchQuery()) == []
