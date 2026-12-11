# ruff: noqa: E501  (sample payloads keep real-world line lengths)
"""LinkedIn guest job search provider, against mocked HTML (never the network)."""

import httpx

from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import get_provider_class
from app.job_discovery.providers.linkedin import (
    LinkedInProvider,
    parse_detail,
    parse_search_cards,
)
from app.models.enums import EmploymentType, ExperienceLevel, JobSource
from tests.job_board_fixtures import (
    RecordingTransport,
    assert_contract,
    html_response,
    raising,
    static,
)


def _card(job_id: str, title: str, company: str, location: str, extra: str = "") -> str:
    return f"""
<li>
  <div class="base-card relative w-full hover:no-underline base-card--link base-search-card
      base-search-card--link job-search-card" data-entity-urn="urn:li:jobPosting:{job_id}"
      data-impression-id="jobs-search-result-0" data-reference-id="abc==" data-tracking-id="xyz==">
    <a class="base-card__full-link absolute top-0 right-0 bottom-0 left-0 p-0 z-[2]"
       href="https://in.linkedin.com/jobs/view/{title.lower().replace(" ", "-")}-at-acme-{job_id}?position=1&amp;pageNum=0&amp;refId=abc&amp;trackingId=xyz"
       data-tracking-control-name="public_jobs_jserp-result_search-card">
      <span class="sr-only">{title}</span>
    </a>
    <div class="search-entity-media">
      <img class="artdeco-entity-image artdeco-entity-image--square-4" data-delayed-url="https://media.licdn.com/dms/image/C4D0BAQ/company-logo_100_100/0/acme?e=2147483647&amp;v=beta" alt="{company}">
    </div>
    <div class="base-search-card__info">
      <h3 class="base-search-card__title">
            {title}
          </h3>
      <h4 class="base-search-card__subtitle">
          <a class="hidden-nested-link" href="https://in.linkedin.com/company/acme?trk=public_jobs_jserp-result_job-search-card-subtitle" data-tracking-control-name="public_jobs_jserp-result_job-search-card-subtitle">
            {company}
          </a>
      </h4>
      <div class="base-search-card__metadata">
          <span class="job-search-card__location">
            {location}
          </span>
          {extra}
          <time class="job-search-card__listdate" datetime="2026-12-01">
            1 week ago
          </time>
      </div>
    </div>
  </div>
</li>"""


SEARCH_PAGE = _card(
    "4012345678", "Senior Python Developer", "Acme Technologies", "Bengaluru, Karnataka, India"
) + _card(
    "4012345679",
    "Backend Engineer",
    "Globex &amp; Co",
    "Hyderabad, Telangana, India",
    extra='<div class="job-posting-benefits text-sm"><span class="job-posting-benefits__text">'
    "Easy Apply</span></div>",
)

DETAIL_EXTERNAL = """
<section class="top-card-layout">
  <code id="applyUrl" style="display: none"><!--"https://www.linkedin.com/jobs/view/externalApply/4012345678?url=https%3A%2F%2Fcareers%2Eacme%2Ecom%2Fjobs%2F123%3Fsource%3Dlinkedin&amp;urlHash=abcd"--></code>
  <a class="topcard__link" href="#">Apply</a>
</section>
<div class="description__text description__text--rich">
  <section class="show-more-less-html" data-max-lines="5">
    <div class="show-more-less-html__markup show-more-less-html__markup--clamp-after-5 relative overflow-hidden">
      <strong>About the role</strong><br>We build data platforms with Python, Django and PostgreSQL.
      <ul><li>5+ years of Python</li><li>AWS and Docker</li></ul>
    </div>
  </section>
</div>
<ul class="description__job-criteria-list">
  <li class="description__job-criteria-item">
    <h3 class="description__job-criteria-subheader">Seniority level</h3>
    <span class="description__job-criteria-text description__job-criteria-text--criteria">
      Mid-Senior level
    </span>
  </li>
  <li class="description__job-criteria-item">
    <h3 class="description__job-criteria-subheader">Employment type</h3>
    <span class="description__job-criteria-text description__job-criteria-text--criteria">
      Full-time
    </span>
  </li>
</ul>
"""

DETAIL_EASY_APPLY = """
<button class="sign-up-modal__outlet top-card-layout__cta--primary btn-md btn-primary"
        data-tracking-control-name="public_jobs_apply-link-onsite">Easy Apply</button>
<div class="show-more-less-html__markup">Build REST APIs in Go and Python. Kubernetes a plus.</div>
"""


def _router(*, search: str = SEARCH_PAGE, empty_after_first: bool = True) -> RecordingTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/seeMoreJobPostings/search"):
            start = int(request.url.params.get("start", "0"))
            return html_response(search if start == 0 or not empty_after_first else "")
        if path.endswith("/jobPosting/4012345678"):
            return html_response(DETAIL_EXTERNAL)
        if path.endswith("/jobPosting/4012345679"):
            return html_response(DETAIL_EASY_APPLY)
        raise AssertionError(f"unexpected request {request.url}")

    return RecordingTransport(handle)


def _provider(transport: httpx.AsyncBaseTransport, **kwargs: object) -> LinkedInProvider:
    return LinkedInProvider(
        keywords=["python developer"],
        locations=["India"],
        page_delay_seconds=0,
        transport=transport,
        **kwargs,  # type: ignore[arg-type]
    )


def test_registered() -> None:
    assert get_provider_class(JobProviderName.LINKEDIN) is LinkedInProvider


def test_parse_search_cards() -> None:
    cards = parse_search_cards(SEARCH_PAGE)
    assert [c["job_id"] for c in cards] == ["4012345678", "4012345679"]
    assert cards[0]["title"] == "Senior Python Developer"
    assert cards[0]["company"] == "Acme Technologies"
    assert cards[0]["location"] == "Bengaluru, Karnataka, India"
    assert cards[0]["posted"] == "2026-12-01"
    assert cards[0]["logo"].startswith("https://media.licdn.com/")
    assert cards[1]["company"] == "Globex & Co"
    assert cards[1]["easy_apply"] is True
    assert cards[0]["easy_apply"] is False


def test_parse_detail_unwraps_external_apply_url() -> None:
    detail = parse_detail(DETAIL_EXTERNAL)
    assert detail["external_apply_url"] == "https://careers.acme.com/jobs/123?source=linkedin"
    assert detail["easy_apply"] is False
    assert detail["criteria"]["seniority level"] == "Mid-Senior level"
    assert "Django" in detail["description"]


async def test_fetch_jobs_with_details() -> None:
    transport = _router()
    jobs = await _provider(transport).fetch_jobs(JobSearchQuery())

    assert len(jobs) == 2
    acme, globex = jobs
    for job in jobs:
        assert_contract(job)
        assert job.metadata["board"] == "linkedin"
        assert job.source is JobSource.LINKEDIN

    assert acme.source_url == "https://www.linkedin.com/jobs/view/4012345678/"
    assert acme.metadata["apply_url"] == "https://careers.acme.com/jobs/123?source=linkedin"
    assert acme.metadata["easy_apply"] is False
    assert acme.experience_level is ExperienceLevel.SENIOR
    assert acme.employment_type is EmploymentType.FULL_TIME
    assert "Python" in acme.skills
    assert acme.posted_date is not None

    assert globex.metadata["easy_apply"] is True
    assert globex.metadata["apply_url"] == globex.source_url

    search_request = transport.requests[0]
    assert search_request.url.params["keywords"] == "python developer"
    assert search_request.url.params["location"] == "India"
    assert "Mozilla/5.0" in search_request.headers["user-agent"]


async def test_search_falls_back_to_query_keywords_and_respects_page_cap_and_limit() -> None:
    transport = _router(empty_after_first=False)  # every page returns the same 2 cards
    provider = LinkedInProvider(
        page_delay_seconds=0,
        transport=transport,
        max_pages=2,
        options={"fetch_details": False, "f_TPR": "r86400"},
    )
    jobs = await provider.fetch_jobs(JobSearchQuery(keywords=["golang"], limit=1))

    assert len(jobs) == 1
    search_calls = [r for r in transport.requests if "seeMoreJobPostings" in r.url.path]
    assert len(search_calls) == 1  # limit reached after the first page
    assert search_calls[0].url.params["keywords"] == "golang"
    assert search_calls[0].url.params["f_TPR"] == "r86400"
    assert jobs[0].description == ""


async def test_page_cap_stops_paging() -> None:
    transport = _router(empty_after_first=False)
    provider = LinkedInProvider(
        page_delay_seconds=0, transport=transport, max_pages=3, options={"fetch_details": False}
    )
    await provider.fetch_jobs(JobSearchQuery(keywords=["python"], limit=100))
    assert len([r for r in transport.requests if "seeMoreJobPostings" in r.url.path]) == 3


async def test_detail_failure_keeps_card_data() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if "seeMoreJobPostings" in request.url.path:
            start = request.url.params.get("start")
            return html_response(SEARCH_PAGE if start == "0" else "")
        return html_response("", status=500)

    jobs = await _provider(RecordingTransport(handle)).fetch_jobs(JobSearchQuery())
    assert len(jobs) == 2
    assert jobs[0].metadata["apply_url"] == jobs[0].source_url


async def test_blocked_status_999_returns_empty() -> None:
    assert await _provider(static(html_response("", status=999))).fetch_jobs(JobSearchQuery()) == []


async def test_rate_limited_returns_empty() -> None:
    assert await _provider(static(html_response("", status=429))).fetch_jobs(JobSearchQuery()) == []


async def test_authwall_page_returns_empty() -> None:
    page = "<html><title>Sign Up | LinkedIn</title><div class='authwall'>Join now</div></html>"
    assert await _provider(static(html_response(page))).fetch_jobs(JobSearchQuery()) == []


async def test_network_error_returns_empty() -> None:
    transport = raising(httpx.ConnectError("boom"))
    assert await _provider(transport).fetch_jobs(JobSearchQuery()) == []


async def test_garbage_html_returns_empty() -> None:
    assert (
        await _provider(static(html_response("<p>nothing</p>"))).fetch_jobs(JobSearchQuery()) == []
    )
