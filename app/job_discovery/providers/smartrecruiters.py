"""SmartRecruiters Posting API provider (one company per provider).

Public, unauthenticated API:

- list: `GET https://api.smartrecruiters.com/v1/companies/{company}/postings?limit=&offset=&q=`
  -> `{"totalFound": N, "content": [{"id", "uuid", "name", "releasedDate",
  "location": {"city", "region", "country", "remote", "hybrid", "fullLocation"},
  "typeOfEmployment": {"label"}, "experienceLevel": {"id", "label"},
  "department": {"label"}, "ref": "<detail url>"}]}`
- detail: `GET .../postings/{id}` -> adds `jobAd.sections` (HTML description,
  qualifications), `postingUrl`, and `applyUrl`.

`board_token` is the company identifier from
`https://jobs.smartrecruiters.com/{company}` (case-sensitive on some boards).
Verified only against mocked responses.
"""

from typing import Any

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
from app.models.enums import EmploymentType, ExperienceLevel, JobSource, RemoteType

API_URL = "https://api.smartrecruiters.com/v1/companies/{company}/postings"
PUBLIC_URL = "https://jobs.smartrecruiters.com/{company}/{posting_id}"
PAGE_SIZE = 100
_EMPLOYMENT = {
    "full-time": EmploymentType.FULL_TIME,
    "permanent": EmploymentType.FULL_TIME,
    "part-time": EmploymentType.PART_TIME,
    "contract": EmploymentType.CONTRACT,
    "contractor": EmploymentType.CONTRACT,
    "internship": EmploymentType.INTERNSHIP,
    "intern": EmploymentType.INTERNSHIP,
    "temporary": EmploymentType.TEMPORARY,
    "freelance": EmploymentType.FREELANCE,
}
_EXPERIENCE = {
    "internship": ExperienceLevel.INTERN,
    "entry_level": ExperienceLevel.ENTRY,
    "associate": ExperienceLevel.JUNIOR,
    "mid_senior_level": ExperienceLevel.SENIOR,
    "director": ExperienceLevel.EXECUTIVE,
    "executive": ExperienceLevel.EXECUTIVE,
}


@register_provider(JobProviderName.SMARTRECRUITERS)
class SmartRecruitersProvider(ResilientJobProvider):
    """Fetches postings from one company's SmartRecruiters board."""

    board_name = "smartrecruiters"

    def __init__(self, board_token: str, **kwargs: Any) -> None:
        super().__init__(board_token, **kwargs)

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.SMARTRECRUITERS

    @property
    def source(self) -> JobSource:
        return JobSource.COMPANY_SITE

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        limit = self.effective_limit(query)
        url = API_URL.format(company=self.board_token)
        postings: dict[str, dict[str, Any]] = {}
        for keyword in self.effective_keywords(query) or [""]:
            for page in range(self.max_pages):
                if len(postings) >= limit:
                    break
                params: dict[str, Any] = {"limit": PAGE_SIZE, "offset": page * PAGE_SIZE}
                if keyword:
                    params["q"] = keyword
                payload = await self._request_json(
                    "GET", url, params=params, headers={"Accept": "application/json"}
                )
                raw = payload.get("content") if isinstance(payload, dict) else None
                if not raw:
                    break
                for posting in raw:
                    if isinstance(posting, dict) and posting.get("id") and posting.get("name"):
                        postings.setdefault(str(posting["id"]), posting)
                total = payload.get("totalFound")
                if len(raw) < PAGE_SIZE or (
                    isinstance(total, int) and (page + 1) * PAGE_SIZE >= total
                ):
                    break

        jobs: list[DiscoveredJob] = []
        fetch_details = self.options.get("fetch_details", True)
        for posting in list(postings.values())[:limit]:
            detail = await self._detail(posting) if fetch_details else {}
            jobs.append(self._to_job({**posting, **detail}))
        return jobs

    async def _detail(self, posting: dict[str, Any]) -> dict[str, Any]:
        ref = posting.get("ref") or f"{API_URL.format(company=self.board_token)}/{posting['id']}"
        try:
            payload = await self._request_json("GET", ref, headers={"Accept": "application/json"})
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _to_job(self, raw: dict[str, Any]) -> DiscoveredJob:
        title = raw["name"]
        company = self.company_name or (raw.get("company") or {}).get("name") or self.board_token
        loc = raw.get("location") or {}
        location = normalize_location(
            loc.get("fullLocation")
            or ", ".join(str(loc[k]) for k in ("city", "region", "country") if loc.get(k))
        )
        sections = (raw.get("jobAd") or {}).get("sections") or {}
        description = strip_html(
            "\n\n".join(
                str((sections.get(key) or {}).get("text") or "")
                for key in ("companyDescription", "jobDescription", "qualifications")
            )
        )
        requirements_text = strip_html((sections.get("qualifications") or {}).get("text"))
        requirements = [line.strip() for line in requirements_text.split("\n") if line.strip()]
        if loc.get("remote"):
            remote_type: RemoteType | None = RemoteType.REMOTE
        elif loc.get("hybrid"):
            remote_type = RemoteType.HYBRID
        else:
            remote_type = guess_remote_type(title, location or "", description)
        salary_min, salary_max, currency = extract_salary_from_text(description)
        employment = (raw.get("typeOfEmployment") or {}).get("label") or (
            raw.get("typeOfEmployment") or {}
        ).get("id")
        experience_id = str((raw.get("experienceLevel") or {}).get("id") or "")
        public_url = raw.get("postingUrl") or PUBLIC_URL.format(
            company=self.board_token, posting_id=raw["id"]
        )
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=remote_type,
            salary_min=salary_min,
            salary_max=salary_max,
            currency=currency,
            employment_type=_EMPLOYMENT.get(str(employment or "").lower()),
            experience_level=_EXPERIENCE.get(experience_id)
            or guess_experience_level(title, description),
            description=description,
            requirements=requirements,
            skills=extract_skills(title, description),
            source=self.source,
            source_url=public_url,
            posted_date=parse_date(raw.get("releasedDate")),
            metadata=job_metadata(
                "smartrecruiters",
                raw.get("applyUrl") or public_url,
                easy_apply=False,
                smartrecruiters_id=raw.get("id"),
                department=(raw.get("department") or {}).get("label"),
            ),
        )
