"""JSearch (RapidAPI) provider: Google for Jobs results via an official API key.

`GET https://jsearch.p.rapidapi.com/search?query=<keywords> in <location>&page=&num_pages=1`
with headers `X-RapidAPI-Key: $JSEARCH_API_KEY` and
`X-RapidAPI-Host: jsearch.p.rapidapi.com`.

JSearch aggregates Google for Jobs, so one search returns postings
published on LinkedIn, Indeed, Glassdoor, ZipRecruiter, Naukri and company
career sites. This is the supported route for **Indeed and Glassdoor**
(both sit behind Cloudflare and are never scraped directly). `job_publisher`
decides `metadata["board"]`; `apply_options[].is_direct` /
`job_apply_is_direct` pick the company's own application page as
`metadata["apply_url"]` whenever Google knows one.

Without `JSEARCH_API_KEY` the provider logs a warning and returns `[]`.
Verified only against mocked responses.

Options (`BoardSearch.options`): `country` (ISO code, e.g. `in`, `us`),
`date_posted` (`all|today|3days|week|month`), `remote_jobs_only` (bool),
`employment_types` (e.g. `FULLTIME,CONTRACTOR`), `job_requirements`,
`language`.
"""

from typing import Any

from loguru import logger

from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.parser import (
    extract_salary_from_text,
    extract_skills,
    guess_experience_level,
    guess_remote_type,
    normalize_location,
)
from app.job_discovery.providers.base import register_provider
from app.job_discovery.providers.search_base import (
    ResilientJobProvider,
    as_float,
    job_board_settings,
    job_metadata,
    parse_date,
)
from app.models.enums import EmploymentType, JobSource, RemoteType

SEARCH_URL = "https://jsearch.p.rapidapi.com/search"
_HOST = "jsearch.p.rapidapi.com"
_PASSTHROUGH_OPTIONS = (
    "country",
    "date_posted",
    "remote_jobs_only",
    "employment_types",
    "job_requirements",
    "language",
)

# Substring of the lower-cased publisher name -> board.
_PUBLISHER_BOARDS: list[tuple[str, str]] = [
    ("linkedin", "linkedin"),
    ("indeed", "indeed"),
    ("glassdoor", "glassdoor"),
    ("ziprecruiter", "ziprecruiter"),
    ("naukri", "naukri"),
    ("foundit", "foundit"),
    ("monster", "foundit"),
    ("unstop", "unstop"),
    ("adzuna", "adzuna"),
    ("myworkdayjobs", "workday"),
    ("workday", "workday"),
    ("smartrecruiters", "smartrecruiters"),
    ("greenhouse", "greenhouse"),
    ("lever", "lever"),
    ("ashby", "ashby"),
    ("workable", "workable"),
]
_BOARD_SOURCES = {
    "linkedin": JobSource.LINKEDIN,
    "indeed": JobSource.INDEED,
    "glassdoor": JobSource.GLASSDOOR,
    "company_site": JobSource.COMPANY_SITE,
    "workday": JobSource.COMPANY_SITE,
    "smartrecruiters": JobSource.COMPANY_SITE,
    "greenhouse": JobSource.COMPANY_SITE,
    "lever": JobSource.COMPANY_SITE,
    "ashby": JobSource.COMPANY_SITE,
    "workable": JobSource.COMPANY_SITE,
}
_EMPLOYMENT = {
    "FULLTIME": EmploymentType.FULL_TIME,
    "PARTTIME": EmploymentType.PART_TIME,
    "CONTRACTOR": EmploymentType.CONTRACT,
    "INTERN": EmploymentType.INTERNSHIP,
}
_YEARLY_MULTIPLIER = {"YEAR": 1, "MONTH": 12, "WEEK": 52, "HOUR": 2080}


def board_for_publisher(publisher: str | None, employer: str | None, is_direct: bool) -> str:
    name = (publisher or "").lower()
    for needle, board in _PUBLISHER_BOARDS:
        if needle in name:
            return board
    employer_name = (employer or "").lower()
    if is_direct or (employer_name and employer_name in name) or "career" in name:
        return "company_site"
    return "other"


@register_provider(JobProviderName.JSEARCH)
class JSearchProvider(ResilientJobProvider):
    """Google-for-Jobs search through the JSearch API (needs `JSEARCH_API_KEY`)."""

    board_name = "jsearch"

    def __init__(self, *args: Any, api_key: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._api_key = api_key

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.JSEARCH

    @property
    def source(self) -> JobSource:
        return JobSource.OTHER

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        api_key = self._api_key or job_board_settings().jsearch_api_key
        if not api_key:
            logger.warning(
                "JSearch skipped: set JSEARCH_API_KEY (RapidAPI) to read Indeed, Glassdoor and "
                "Google for Jobs results."
            )
            return []
        headers = {"X-RapidAPI-Key": api_key, "X-RapidAPI-Host": _HOST}
        limit = self.effective_limit(query)
        jobs: list[DiscoveredJob] = []
        for keyword, location in self.search_terms(query):
            text = " ".join(filter(None, [keyword, f"in {location}" if location else ""]))
            if not text:
                continue
            for page in range(1, self.max_pages + 1):
                if len(jobs) >= limit:
                    break
                params: dict[str, Any] = {"query": text, "page": page, "num_pages": 1}
                params.update(self.passthrough(_PASSTHROUGH_OPTIONS))
                if query.remote_only:
                    params.setdefault("remote_jobs_only", "true")
                payload = await self._request_json(
                    "GET", SEARCH_URL, params=params, headers=headers
                )
                raw_jobs = payload.get("data") if isinstance(payload, dict) else None
                if not raw_jobs:
                    break
                jobs.extend(j for j in (self._parse_job(r) for r in raw_jobs) if j is not None)
        return jobs

    def _parse_job(self, raw: dict[str, Any]) -> DiscoveredJob | None:
        title = raw.get("job_title")
        company = raw.get("employer_name")
        apply_link = raw.get("job_apply_link")
        source_url = apply_link or raw.get("job_google_link")
        if not title or not company or not source_url:
            return None

        direct_option = next(
            (
                o
                for o in raw.get("apply_options") or []
                if isinstance(o, dict) and o.get("is_direct") and o.get("apply_link")
            ),
            None,
        )
        is_direct = bool(raw.get("job_apply_is_direct"))
        apply_url = (
            (apply_link if is_direct and apply_link else None)
            or (direct_option or {}).get("apply_link")
            or apply_link
            or source_url
        )
        board = board_for_publisher(raw.get("job_publisher"), company, is_direct)

        description = str(raw.get("job_description") or "")
        location = normalize_location(
            raw.get("job_location")
            or ", ".join(
                str(raw[k]) for k in ("job_city", "job_state", "job_country") if raw.get(k)
            )
        )
        highlights = raw.get("job_highlights") or {}
        requirements = [str(q) for q in highlights.get("Qualifications") or []]
        salary_min, salary_max, currency = self._salary(raw, description)
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=RemoteType.REMOTE
            if raw.get("job_is_remote")
            else guess_remote_type(title, location or "", description),
            salary_min=salary_min,
            salary_max=salary_max,
            currency=currency,
            employment_type=_EMPLOYMENT.get(str(raw.get("job_employment_type") or "").upper()),
            experience_level=guess_experience_level(title, description),
            description=description,
            requirements=requirements,
            skills=extract_skills(title, description, " ".join(requirements)),
            source=_BOARD_SOURCES.get(board, JobSource.OTHER),
            source_url=source_url,
            posted_date=parse_date(
                raw.get("job_posted_at_datetime_utc") or raw.get("job_posted_at_timestamp")
            ),
            company_logo=raw.get("employer_logo"),
            metadata=job_metadata(
                board,
                apply_url,
                easy_apply=False,
                jsearch_id=raw.get("job_id"),
                publisher=raw.get("job_publisher"),
                google_link=raw.get("job_google_link"),
                employer_website=raw.get("employer_website"),
            ),
        )

    def _salary(
        self, raw: dict[str, Any], description: str
    ) -> tuple[float | None, float | None, str | None]:
        low, high = as_float(raw.get("job_min_salary")), as_float(raw.get("job_max_salary"))
        if low is None and high is None:
            return extract_salary_from_text(description)
        multiplier = _YEARLY_MULTIPLIER.get(str(raw.get("job_salary_period") or "YEAR").upper(), 1)
        return (
            low * multiplier if low is not None else None,
            high * multiplier if high is not None else None,
            raw.get("job_salary_currency"),
        )
