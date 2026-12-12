"""LinkedIn public guest job search provider.

Reads the same logged-out endpoints linkedin.com's own public job search
page loads in a browser (no account, no login, no cookies):

- search: `GET https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search
  ?keywords=&location=&start=` - an HTML fragment of `<li>` job cards (about
  10 per page); `start` advances by however many cards came back.
- detail: `GET https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}` -
  an HTML fragment with the full description, job criteria (seniority,
  employment type), and either a hidden `<code id="applyUrl">` (offsite apply
  on the company's site) or an "Easy Apply" button.

Parsing is regex-based over these small, stable fragments, so no HTML
parser dependency is needed. LinkedIn rate-limits guest traffic hard
(HTTP 429/999, or an auth-wall page): the polite page delay, page cap and
detail cap keep traffic low, and any block is logged and yields `[]`.

Verified only against mocked responses (see `tests/test_job_discovery_linkedin.py`).
Options (`BoardSearch.options`): `fetch_details` (default true),
`max_details` (default = limit), `f_TPR` (e.g. `r86400` = last 24 h),
`f_WT` (`1` onsite, `2` remote, `3` hybrid), `f_AL` (`true` = Easy Apply only),
`geoId`.
"""

import asyncio
import html
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.parser import (
    extract_salary_from_text,
    extract_skills,
    guess_experience_level,
    guess_remote_type,
    normalize_location,
    strip_html,
)
from app.job_discovery.providers.base import register_provider
from app.job_discovery.providers.search_base import (
    ResilientJobProvider,
    job_metadata,
    parse_date,
)
from app.models.enums import EmploymentType, ExperienceLevel, JobSource

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
VIEW_URL = "https://www.linkedin.com/jobs/view/{job_id}/"

_PASSTHROUGH_OPTIONS = ("f_TPR", "f_WT", "f_AL", "f_E", "f_JT", "geoId", "sortBy")

_CARD_SPLIT = re.compile(r"<li[\s>]", re.IGNORECASE)
_URN = re.compile(r"urn:li:jobPosting:(\d+)")
_VIEW_ID = re.compile(r"/jobs/view/(?:[^\"'?]*?-)?(\d{6,})")
_HREF_FULL_LINK = re.compile(
    r'class="[^"]*base-card__full-link[^"]*"[^>]*href="([^"]+)"|'
    r'href="([^"]+)"[^>]*class="[^"]*base-card__full-link',
    re.IGNORECASE,
)
_TITLE = re.compile(r"<h3[^>]*base-search-card__title[^>]*>(.*?)</h3>", re.IGNORECASE | re.DOTALL)
_COMPANY = re.compile(
    r"<h4[^>]*base-search-card__subtitle[^>]*>(.*?)</h4>", re.IGNORECASE | re.DOTALL
)
_LOCATION = re.compile(
    r"<span[^>]*job-search-card__location[^>]*>(.*?)</span>", re.IGNORECASE | re.DOTALL
)
_DATETIME = re.compile(r'<time[^>]*datetime="([^"]+)"', re.IGNORECASE)
_LOGO = re.compile(r'<img[^>]*(?:data-delayed-url|src)="(https://media\.licdn\.com[^"]+)"')
_SALARY = re.compile(
    r"<span[^>]*job-search-card__salary-info[^>]*>(.*?)</span>", re.IGNORECASE | re.DOTALL
)
_EASY_APPLY = re.compile(r"easy\s+apply", re.IGNORECASE)

_DESCRIPTION = re.compile(
    r"<div[^>]*show-more-less-html__markup[^>]*>(.*?)</div>", re.IGNORECASE | re.DOTALL
)
_CRITERIA = re.compile(
    r"<h3[^>]*description__job-criteria-subheader[^>]*>(.*?)</h3>\s*"
    r"<span[^>]*description__job-criteria-text[^>]*>(.*?)</span>",
    re.IGNORECASE | re.DOTALL,
)
_APPLY_URL_CODE = re.compile(
    r'<code[^>]*id="applyUrl"[^>]*>\s*<!--\s*"?(.*?)"?\s*-->', re.IGNORECASE | re.DOTALL
)

_EMPLOYMENT_TYPES = {
    "full-time": EmploymentType.FULL_TIME,
    "part-time": EmploymentType.PART_TIME,
    "contract": EmploymentType.CONTRACT,
    "internship": EmploymentType.INTERNSHIP,
    "temporary": EmploymentType.TEMPORARY,
}
_SENIORITY = {
    "internship": ExperienceLevel.INTERN,
    "entry level": ExperienceLevel.ENTRY,
    "associate": ExperienceLevel.JUNIOR,
    "mid-senior level": ExperienceLevel.SENIOR,
    "director": ExperienceLevel.EXECUTIVE,
    "executive": ExperienceLevel.EXECUTIVE,
}


def _text(fragment: str | None) -> str:
    return html.unescape(strip_html(fragment or "")).strip()


@register_provider(JobProviderName.LINKEDIN)
class LinkedInProvider(ResilientJobProvider):
    """Keyword search over LinkedIn's public (guest) job listings."""

    board_name = "linkedin"

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.LINKEDIN

    @property
    def source(self) -> JobSource:
        return JobSource.LINKEDIN

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        limit = self.effective_limit(query)
        cards: dict[str, dict[str, Any]] = {}
        for keyword, location in self.search_terms(query):
            start = 0
            for _ in range(self.max_pages):
                if len(cards) >= limit:
                    break
                params: dict[str, Any] = {"keywords": keyword, "location": location, "start": start}
                params.update(self.passthrough(_PASSTHROUGH_OPTIONS))
                page = await self._request_html(SEARCH_URL, params=params, expect="jobPosting")
                page_cards = parse_search_cards(page)
                if not page_cards:
                    break
                for card in page_cards:
                    cards.setdefault(card["job_id"], card)
                start += len(page_cards)

        selected = list(cards.values())[:limit]
        if self.options.get("fetch_details", True):
            max_details = int(self.options.get("max_details", limit))
            # Descriptions are one request each; LinkedIn throttles quick bursts,
            # so space them out more than search pages (2x the page delay).
            extra = float(self.options.get("detail_delay_seconds", self.page_delay_seconds * 2))
            for card in selected[:max_details]:
                if extra > self.page_delay_seconds:
                    await asyncio.sleep(extra - self.page_delay_seconds)
                card.update(await self._detail(card["job_id"]))
        return [job for job in (self._to_job(card) for card in selected) if job is not None]

    async def _detail(self, job_id: str) -> dict[str, Any]:
        """Best-effort detail fetch; a failure keeps the card-only data."""
        try:
            page = await self._request_html(DETAIL_URL.format(job_id=job_id))
        except Exception:
            return {}
        return parse_detail(page)

    def _to_job(self, card: dict[str, Any]) -> DiscoveredJob | None:
        title, company = card.get("title"), card.get("company")
        if not title or not company:
            return None
        description = card.get("description", "")
        location = normalize_location(card.get("location"))
        salary_text = card.get("salary") or description
        salary_min, salary_max, currency = extract_salary_from_text(salary_text)
        criteria: dict[str, str] = card.get("criteria", {})
        seniority = criteria.get("seniority level", "").lower()
        employment = criteria.get("employment type", "").lower()
        source_url = VIEW_URL.format(job_id=card["job_id"])
        easy_apply = bool(card.get("easy_apply")) and not card.get("external_apply_url")
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=guess_remote_type(title, location or "", description),
            salary_min=salary_min,
            salary_max=salary_max,
            currency=currency,
            employment_type=_EMPLOYMENT_TYPES.get(employment),
            experience_level=_SENIORITY.get(seniority)
            or guess_experience_level(title, description),
            description=description,
            skills=extract_skills(title, description),
            source=self.source,
            source_url=source_url,
            posted_date=parse_date(card.get("posted")),
            company_logo=card.get("logo"),
            metadata=job_metadata(
                "linkedin",
                card.get("external_apply_url") or source_url,
                easy_apply=easy_apply,
                linkedin_id=card["job_id"],
                criteria=criteria or None,
            ),
        )


async def refetch_description(
    job: DiscoveredJob, provider: "LinkedInProvider | None" = None
) -> DiscoveredJob | None:
    """Fetch the description of a LinkedIn job that was saved without one
    (LinkedIn throttled the detail request). None if it still isn't available."""
    job_id = (job.metadata or {}).get("linkedin_id")
    if not job_id:
        return None
    detail = await (provider or LinkedInProvider())._detail(str(job_id))
    description = detail.get("description") or ""
    if not description.strip():
        return None
    return job.model_copy(
        update={
            "description": description,
            "skills": extract_skills(job.title, description),
            "remote_type": job.remote_type
            or guess_remote_type(job.title, job.location or "", description),
        }
    )


def parse_search_cards(page: str) -> list[dict[str, Any]]:
    """Parse the job cards from one guest search HTML fragment."""
    cards: list[dict[str, Any]] = []
    for chunk in _CARD_SPLIT.split(page):
        job_id = _card_id(chunk)
        title_match = _TITLE.search(chunk)
        if not job_id or not title_match:
            continue
        company_match = _COMPANY.search(chunk)
        location_match = _LOCATION.search(chunk)
        date_match = _DATETIME.search(chunk)
        logo_match = _LOGO.search(chunk)
        salary_match = _SALARY.search(chunk)
        cards.append(
            {
                "job_id": job_id,
                "title": _text(title_match.group(1)),
                "company": _text(company_match.group(1)) if company_match else "",
                "location": _text(location_match.group(1)) if location_match else None,
                "posted": date_match.group(1) if date_match else None,
                "logo": html.unescape(logo_match.group(1)) if logo_match else None,
                "salary": _text(salary_match.group(1)) if salary_match else None,
                "easy_apply": bool(_EASY_APPLY.search(chunk)),
            }
        )
    return cards


def _card_id(chunk: str) -> str | None:
    urn = _URN.search(chunk)
    if urn:
        return urn.group(1)
    link = _HREF_FULL_LINK.search(chunk)
    href = (link.group(1) or link.group(2)) if link else ""
    view = _VIEW_ID.search(href or chunk)
    return view.group(1) if view else None


def parse_detail(page: str) -> dict[str, Any]:
    """Parse description, criteria, and apply route from a job detail fragment."""
    detail: dict[str, Any] = {}
    description = _DESCRIPTION.search(page)
    if description:
        detail["description"] = _text(description.group(1))
    criteria = {_text(k).lower(): _text(v) for k, v in _CRITERIA.findall(page)}
    if criteria:
        detail["criteria"] = criteria
    apply_code = _APPLY_URL_CODE.search(page)
    if apply_code:
        detail["external_apply_url"] = _external_url(html.unescape(apply_code.group(1)))
        detail["easy_apply"] = False
    elif _EASY_APPLY.search(page):
        detail["easy_apply"] = True
    return detail


def _external_url(apply_url: str) -> str:
    """Unwrap LinkedIn's `externalApply/...?url=<company url>` redirect when present."""
    parsed = urlparse(apply_url)
    target = parse_qs(parsed.query).get("url")
    if target and target[0].startswith("http"):
        return unquote(target[0])
    return apply_url
