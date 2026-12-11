"""Foundit (formerly Monster India) job search provider.

Uses the JSON "middleware" endpoint foundit.in's search page calls:
`GET https://www.foundit.in/middleware/jobsearch?query=&locations=&start=&limit=&sort=1`
which returns `{"jobSearchResponse": {"data": [...], "meta": {...}}}`. Each
posting carries `jobId`, `title`, `companyName`, `locations`, structured
`minimumExperience`/`maximumExperience` and `minimumSalary`/`maximumSalary`
objects, `skills`, a relative `seoJdUrl`, epoch-ms `postedAt`/`createdAt`,
an optional external `redirectUrl`, and `quickApplyJob` (Foundit's one-click
apply flag, mapped to `easy_apply`).

The field names are taken from the site's current web client and are read
tolerantly (several aliases each). Verified only against mocked responses.

Options (`BoardSearch.options`): `experienceRanges` (e.g. `"3~6"`),
`results_per_page` (default 15), `site` (default `https://www.foundit.in`;
use e.g. `https://www.foundit.sg` for other regions).
"""

from typing import Any

from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.parser import (
    extract_skills,
    guess_experience_level,
    guess_remote_type,
    normalize_location,
    strip_html,
)
from app.job_discovery.providers.base import register_provider
from app.job_discovery.providers.search_base import (
    ResilientJobProvider,
    as_float,
    experience_level_from_years,
    job_metadata,
    parse_date,
)
from app.models.enums import EmploymentType, JobSource

DEFAULT_SITE = "https://www.foundit.in"
_EMPLOYMENT = {
    "full time": EmploymentType.FULL_TIME,
    "part time": EmploymentType.PART_TIME,
    "contract": EmploymentType.CONTRACT,
    "internship": EmploymentType.INTERNSHIP,
    "temporary": EmploymentType.TEMPORARY,
    "freelance": EmploymentType.FREELANCE,
}


def _years(value: object) -> float | None:
    if isinstance(value, dict):
        return as_float(value.get("years")) if value.get("years") != 0 else 0.0
    if value == 0:
        return 0.0
    return as_float(value)


def _salary(value: object) -> tuple[float | None, str | None]:
    if isinstance(value, dict):
        return as_float(value.get("absoluteValue")), value.get("currency")
    return as_float(value), None


@register_provider(JobProviderName.FOUNDIT)
class FounditProvider(ResilientJobProvider):
    """Keyword search over foundit.in listings."""

    board_name = "foundit"

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.FOUNDIT

    @property
    def source(self) -> JobSource:
        return JobSource.OTHER

    @property
    def site(self) -> str:
        return str(self.options.get("site", DEFAULT_SITE)).rstrip("/")

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        limit = self.effective_limit(query)
        per_page = int(self.options.get("results_per_page", 15))
        jobs: list[DiscoveredJob] = []
        for keyword, location in self.search_terms(query):
            for page in range(self.max_pages):
                if len(jobs) >= limit:
                    break
                params: dict[str, Any] = {
                    "sort": 1,
                    "limit": per_page,
                    "start": page * per_page,
                    "query": keyword,
                    "locations": location,
                    "queryDerived": "true",
                }
                if "experienceRanges" in self.options:
                    params["experienceRanges"] = self.options["experienceRanges"]
                payload = await self._request_json(
                    "GET",
                    f"{self.site}/middleware/jobsearch",
                    params=params,
                    headers={"Accept": "application/json", "Referer": f"{self.site}/srp/results"},
                )
                response = (
                    payload.get("jobSearchResponse", payload) if isinstance(payload, dict) else {}
                )
                raw_jobs = response.get("data") or []
                jobs.extend(j for j in (self._parse_job(r) for r in raw_jobs) if j is not None)
                if len(raw_jobs) < per_page:
                    break
        return jobs

    def _parse_job(self, raw: dict[str, Any]) -> DiscoveredJob | None:
        title = raw.get("title") or raw.get("cleanedJobTitle")
        company = raw.get("companyName") or (raw.get("company") or {}).get("name")
        path = raw.get("seoJdUrl") or raw.get("jdUrl") or raw.get("jobUrl")
        if not path and raw.get("jobId"):
            path = f"/job/{raw['jobId']}"
        if not title or not company or not path:
            return None
        source_url = path if str(path).startswith("http") else f"{self.site}{path}"
        location_value = raw.get("locations")
        if isinstance(location_value, list):
            location_value = ", ".join(
                str(loc.get("city") if isinstance(loc, dict) else loc) for loc in location_value
            )
        location = normalize_location(location_value)
        description = strip_html(raw.get("description") or raw.get("jobDescription"))
        skills_raw = raw.get("skills") or raw.get("itSkills") or []
        tags = [
            str(s.get("text") if isinstance(s, dict) else s).strip()
            for s in (skills_raw if isinstance(skills_raw, list) else str(skills_raw).split(","))
        ]
        tags = [t for t in tags if t and t != "None"]
        salary_min, min_currency = _salary(raw.get("minimumSalary"))
        salary_max, max_currency = _salary(raw.get("maximumSalary"))
        min_years = _years(raw.get("minimumExperience"))
        employment_types = raw.get("employmentTypes") or []
        employment = (
            _EMPLOYMENT.get(str(employment_types[0]).strip().lower()) if employment_types else None
        )
        redirect = raw.get("redirectUrl") or raw.get("applyUrl")
        external = redirect if isinstance(redirect, str) and redirect.startswith("http") else None
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=guess_remote_type(title, location or "", description),
            salary_min=salary_min,
            salary_max=salary_max,
            currency=(min_currency or max_currency) if (salary_min or salary_max) else None,
            employment_type=employment,
            experience_level=experience_level_from_years(min_years)
            or guess_experience_level(title, description),
            description=description,
            requirements=tags,
            skills=extract_skills(title, description, " ".join(tags)),
            source=self.source,
            source_url=source_url,
            posted_date=parse_date(raw.get("postedAt") or raw.get("createdAt")),
            company_logo=raw.get("companyLogoUrl") or raw.get("logoUrl"),
            metadata=job_metadata(
                "foundit",
                external or source_url,
                easy_apply=bool(raw.get("quickApplyJob")) and external is None,
                foundit_id=raw.get("jobId"),
            ),
        )
