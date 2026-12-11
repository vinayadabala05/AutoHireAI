"""Unstop (formerly Dare2Compete) job search provider.

Uses Unstop's public opportunity search JSON:
`GET https://unstop.com/api/public/opportunity/search-result?opportunity=jobs
&page=&per_page=&searchTerm=&oppstatus=open`
which returns a Laravel-style paginator: `{"data": {"data": [...],
"current_page": 1, "last_page": N}}`. Each opportunity has `id`, `title`,
`organisation.name`, `public_url` / `seo_url`, `jobDetail` (locations,
salary range, job type), `required_skills`, an HTML `details` body, and
`updated_at` / `start_date`. Applications happen on Unstop itself, so
`apply_url` is the posting page.

Verified only against mocked responses.

Options (`BoardSearch.options`): `per_page` (default 15), `oppstatus`
(default `open`), `quickApply` (`true` to request only quick-apply roles;
results flagged quick-apply set `easy_apply`).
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
    job_metadata,
    parse_date,
)
from app.models.enums import EmploymentType, JobSource, RemoteType

SEARCH_URL = "https://unstop.com/api/public/opportunity/search-result"
BASE_URL = "https://unstop.com"
_EMPLOYMENT = {
    "full_time": EmploymentType.FULL_TIME,
    "fulltime": EmploymentType.FULL_TIME,
    "part_time": EmploymentType.PART_TIME,
    "parttime": EmploymentType.PART_TIME,
    "contract": EmploymentType.CONTRACT,
    "internship": EmploymentType.INTERNSHIP,
}


@register_provider(JobProviderName.UNSTOP)
class UnstopProvider(ResilientJobProvider):
    """Keyword search over unstop.com job opportunities."""

    board_name = "unstop"

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.UNSTOP

    @property
    def source(self) -> JobSource:
        return JobSource.OTHER

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        limit = self.effective_limit(query)
        per_page = int(self.options.get("per_page", 15))
        jobs: list[DiscoveredJob] = []
        # Unstop has no reliable location parameter; locations are matched later
        # by the autopilot's own filters, so search once per keyword.
        for keyword in self.effective_keywords(query) or [""]:
            for page in range(1, self.max_pages + 1):
                if len(jobs) >= limit:
                    break
                params: dict[str, Any] = {
                    "opportunity": "jobs",
                    "page": page,
                    "per_page": per_page,
                    "searchTerm": keyword,
                    "oppstatus": self.options.get("oppstatus", "open"),
                }
                if self.options.get("quickApply"):
                    params["quickApply"] = "true"
                payload = await self._request_json(
                    "GET", SEARCH_URL, params=params, headers={"Accept": "application/json"}
                )
                paginator = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(paginator, dict):
                    break
                raw_jobs = paginator.get("data") or []
                jobs.extend(j for j in (self._parse_job(r) for r in raw_jobs) if j is not None)
                last_page = paginator.get("last_page")
                if not raw_jobs or (isinstance(last_page, int) and page >= last_page):
                    break
        return jobs

    def _parse_job(self, raw: dict[str, Any]) -> DiscoveredJob | None:
        title = raw.get("title")
        company = (raw.get("organisation") or {}).get("name")
        url = raw.get("seo_url") or raw.get("public_url")
        if not title or not company or not url:
            return None
        source_url = url if str(url).startswith("http") else f"{BASE_URL}/{str(url).lstrip('/')}"
        detail = raw.get("jobDetail") or {}
        locations = detail.get("locations") or raw.get("locations") or []
        if isinstance(locations, list):
            locations = ", ".join(
                str(loc.get("city") if isinstance(loc, dict) else loc) for loc in locations
            )
        location = normalize_location(locations)
        description = strip_html(raw.get("details") or raw.get("description"))
        skills_raw = raw.get("required_skills") or raw.get("skills") or []
        tags = [
            str((s.get("skill_name") or s.get("skill") or "") if isinstance(s, dict) else s).strip()
            for s in skills_raw
        ]
        tags = [t for t in tags if t]
        salary_min = as_float(detail.get("min_salary"))
        salary_max = as_float(detail.get("max_salary"))
        work_mode = str(detail.get("work_mode") or raw.get("region") or "").lower()
        remote_type = (
            RemoteType.REMOTE
            if work_mode in {"online", "remote", "wfh", "work_from_home"}
            else guess_remote_type(title, location or "", description)
        )
        employment = _EMPLOYMENT.get(str(detail.get("timing") or detail.get("type") or "").lower())
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=remote_type,
            salary_min=salary_min,
            salary_max=salary_max,
            currency="INR" if (salary_min or salary_max) else None,
            employment_type=employment,
            experience_level=guess_experience_level(title, description),
            description=description,
            requirements=tags,
            skills=extract_skills(title, description, " ".join(tags)),
            source=self.source,
            source_url=source_url,
            posted_date=parse_date(raw.get("start_date") or raw.get("updated_at")),
            company_logo=raw.get("logoUrl2") or raw.get("logoUrl"),
            metadata=job_metadata(
                "unstop",
                source_url,
                easy_apply=bool(raw.get("quick_apply") or raw.get("isQuickApply")),
                unstop_id=raw.get("id"),
            ),
        )
