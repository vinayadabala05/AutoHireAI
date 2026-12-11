# ruff: noqa: E501  (sample payloads keep real-world line lengths)
"""Naukri job search provider, against mocked JSON (never the network)."""

import httpx

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import get_provider_class
from app.job_discovery.providers.naukri import NaukriProvider
from app.models.enums import ExperienceLevel, JobSource
from tests.job_board_fixtures import (
    RecordingTransport,
    assert_contract,
    html_response,
    json_response,
    raising,
    static,
)

NAUKRI_PAYLOAD = {
    "noOfJobs": 2,
    "jobDetails": [
        {
            "title": "Python Developer",
            "logoPath": "https://img.naukimg.com/logo_images/groups/v1/123.gif",
            "jobId": "011224500123",
            "currency": "INR",
            "footerPlaceholderLabel": "3 Days Ago",
            "footerPlaceholderColor": "grey",
            "companyName": "Acme Technologies Pvt Ltd",
            "isSaved": False,
            "tagsAndSkills": "Python,Django,REST API,PostgreSQL,AWS",
            "placeholders": [
                {"type": "experience", "label": "3-6 Yrs"},
                {"type": "salary", "label": "10-18 Lacs PA"},
                {"type": "location", "label": "Bengaluru, Hyderabad"},
            ],
            "companyId": 456789,
            "jdURL": "/job-listings-python-developer-acme-technologies-bengaluru-3-to-6-years-011224500123",
            "staticUrl": "acme-technologies-jobs-careers-456789",
            "ambitionBoxData": {
                "Url": "https://www.ambitionbox.com/reviews/acme",
                "ReviewsCount": 42,
            },
            "jobDescription": "<p>Design and build <b>Python</b> microservices on AWS.</p>",
            "createdDate": 1764892800000,
            "mode": "jp",
            "board": "1",
        },
        {
            "title": "Senior Backend Engineer",
            "jobId": "011224500124",
            "companyName": "Globex",
            "tagsAndSkills": "Java,Spring Boot,Kafka",
            "placeholders": [
                {"type": "experience", "label": "8-12 Yrs"},
                {"type": "salary", "label": "Not disclosed"},
                {"type": "location", "label": "Remote"},
            ],
            "jdURL": "/job-listings-senior-backend-engineer-globex-remote-8-to-12-years-011224500124",
            "companyApplyUrl": "https://careers.globex.com/apply/987",
            "jobDescription": "Own our Kafka pipelines.",
            "createdDate": 1764892800000,
        },
        {"title": "", "companyName": "Broken"},
    ],
}


def _provider(transport: httpx.AsyncBaseTransport, **kwargs: object) -> NaukriProvider:
    return NaukriProvider(
        keywords=["python developer"],
        locations=["bangalore"],
        page_delay_seconds=0,
        transport=transport,
        **kwargs,  # type: ignore[arg-type]
    )


def test_registered() -> None:
    assert get_provider_class(JobProviderName.NAUKRI) is NaukriProvider


async def test_parses_jobs_and_sends_naukri_headers() -> None:
    transport = static(json_response(NAUKRI_PAYLOAD))
    jobs = await _provider(transport, options={"experience": 3}).fetch_jobs(JobSearchQuery())

    assert len(jobs) == 2
    acme, globex = jobs
    for job in jobs:
        assert_contract(job)
        assert job.metadata["board"] == "naukri"
        assert job.source is JobSource.OTHER

    assert acme.company == "Acme Technologies Pvt Ltd"
    assert acme.source_url.startswith("https://www.naukri.com/job-listings-python-developer")
    assert acme.metadata["apply_url"] == acme.source_url
    assert acme.salary_min == 1_000_000 and acme.salary_max == 1_800_000
    assert acme.currency == "INR"
    assert acme.experience_level is ExperienceLevel.MID
    assert acme.location == "Bengaluru, Hyderabad"
    assert "Python" in acme.skills
    assert "Django" in acme.requirements
    assert acme.posted_date is not None and acme.posted_date.year == 2025

    assert globex.metadata["apply_url"] == "https://careers.globex.com/apply/987"
    assert globex.experience_level is ExperienceLevel.SENIOR
    assert globex.salary_min is None

    request = transport.requests[0]
    assert request.headers["appid"] == "109"
    assert request.headers["systemid"] == "Naukri"
    assert request.url.params["keyword"] == "python developer"
    assert request.url.params["location"] == "bangalore"
    assert request.url.params["experience"] == "3"
    assert request.url.params["pageNo"] == "1"


async def test_paginates_until_short_page() -> None:
    full_page = {"jobDetails": [NAUKRI_PAYLOAD["jobDetails"][0]] * 2}

    def handle(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["pageNo"])
        if page == 1:
            return json_response(
                {
                    "jobDetails": [
                        {**full_page["jobDetails"][0], "jdURL": f"/job-a-{i}"} for i in range(2)
                    ]
                }
            )
        return json_response({"jobDetails": [{**full_page["jobDetails"][0], "jdURL": "/job-b"}]})

    transport = RecordingTransport(handle)
    provider = _provider(transport, options={"results_per_page": 2}, max_pages=5)
    jobs = await provider.fetch_jobs(JobSearchQuery())
    assert len(jobs) == 3
    assert len(transport.requests) == 2


async def test_recaptcha_body_returns_empty() -> None:
    transport = static(json_response({"message": "recaptcha required", "statusCode": 406}))
    assert await _provider(transport).fetch_jobs(JobSearchQuery()) == []


async def test_akamai_block_returns_empty() -> None:
    transport = static(html_response("<html>Access Denied</html>", status=403))
    assert await _provider(transport).fetch_jobs(JobSearchQuery()) == []


async def test_captcha_html_instead_of_json_returns_empty() -> None:
    transport = static(html_response("<html>Please solve this captcha</html>"))
    assert await _provider(transport).fetch_jobs(JobSearchQuery()) == []


async def test_network_error_returns_empty() -> None:
    assert await _provider(raising(httpx.ReadTimeout("slow"))).fetch_jobs(JobSearchQuery()) == []
