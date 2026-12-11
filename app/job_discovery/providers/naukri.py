"""Naukri.com job search provider.

Uses the JSON API naukri.com's own search page calls from the browser:
`GET https://www.naukri.com/jobapi/v3/search?keyword=&location=&pageNo=&noOfResults=`
with the headers the site sends (`appid: 109`, `systemid: Naukri`). Each
result has a title, company, a comma-separated `tagsAndSkills`, an HTML
`jobDescription` snippet, `placeholders` (experience / salary / location
labels such as `"3-6 Yrs"`, `"10-15 Lacs PA"`), a relative `jdURL`, and a
`createdDate` in epoch milliseconds.

Naukri sits behind Akamai bot protection and may answer with HTTP 403 or a
"recaptcha required" JSON body; both are treated as a block, logged, and
yield `[]`. Verified only against mocked responses.

Options (`BoardSearch.options`): `experience` (years, int), `jobAge` (days),
`wfhType` (Naukri's work-from-home filter code), `results_per_page` (default 20).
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
    BlockedError,
    ResilientJobProvider,
    experience_level_from_years,
    job_metadata,
    min_years_from_text,
    parse_date,
    salary_from_lakhs,
)
from app.models.enums import JobSource

SEARCH_URL = "https://www.naukri.com/jobapi/v3/search"
BASE_URL = "https://www.naukri.com"
_HEADERS = {
    "appid": "109",
    "systemid": "Naukri",
    "clientid": "d3skt0p",
    "gid": "LOCATION,INDUSTRY,EDUCATION,FAREA_ROLE",
    "Accept": "application/json",
}
_PASSTHROUGH_OPTIONS = ("experience", "jobAge", "wfhType")
_EXTERNAL_APPLY_KEYS = ("companyApplyUrl", "applyRedirectUrl", "externalApplyUrl", "applyUrl")


def _slug(text: str) -> str:
    return "-".join(text.lower().split())


@register_provider(JobProviderName.NAUKRI)
class NaukriProvider(ResilientJobProvider):
    """Keyword search over naukri.com listings."""

    board_name = "naukri"

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.NAUKRI

    @property
    def source(self) -> JobSource:
        return JobSource.OTHER

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        limit = self.effective_limit(query)
        per_page = int(self.options.get("results_per_page", 20))
        jobs: list[DiscoveredJob] = []
        for keyword, location in self.search_terms(query):
            for page_no in range(1, self.max_pages + 1):
                if len(jobs) >= limit:
                    break
                seo_key = _slug(f"{keyword} jobs" + (f" in {location}" if location else ""))
                params: dict[str, Any] = {
                    "noOfResults": per_page,
                    "urlType": "search_by_keyword",
                    "searchType": "adv",
                    "keyword": keyword,
                    "location": location,
                    "pageNo": page_no,
                    "k": keyword,
                    "l": location,
                    "seoKey": seo_key,
                    "src": "jobsearchDesk",
                    "latLong": "",
                }
                params.update(self.passthrough(_PASSTHROUGH_OPTIONS))
                headers = {**_HEADERS, "Referer": f"{BASE_URL}/{seo_key}"}
                payload = await self._request_json(
                    "GET", SEARCH_URL, params=params, headers=headers
                )
                if not isinstance(payload, dict):
                    break
                if "jobDetails" not in payload and "recaptcha" in str(payload).lower():
                    raise BlockedError("naukri asked for a captcha")
                raw_jobs = payload.get("jobDetails") or []
                jobs.extend(j for j in (self._parse_job(r) for r in raw_jobs) if j is not None)
                if len(raw_jobs) < per_page:
                    break
        return jobs

    def _parse_job(self, raw: dict[str, Any]) -> DiscoveredJob | None:
        title = raw.get("title")
        company = raw.get("companyName")
        jd_url = raw.get("jdURL") or raw.get("staticUrl")
        if not title or not company or not jd_url:
            return None
        source_url = jd_url if str(jd_url).startswith("http") else f"{BASE_URL}{jd_url}"
        placeholders = {
            str(p.get("type")): str(p.get("label") or "")
            for p in raw.get("placeholders") or []
            if isinstance(p, dict)
        }
        location = normalize_location(placeholders.get("location"))
        description = strip_html(raw.get("jobDescription"))
        tags = [t.strip() for t in str(raw.get("tagsAndSkills") or "").split(",") if t.strip()]
        salary_min, salary_max, currency = salary_from_lakhs(placeholders.get("salary"))
        min_years = min_years_from_text(placeholders.get("experience"))
        external = next((raw[k] for k in _EXTERNAL_APPLY_KEYS if raw.get(k)), None)
        skills = list(dict.fromkeys(extract_skills(title, description, " ".join(tags))))
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=guess_remote_type(title, location or "", description),
            salary_min=salary_min,
            salary_max=salary_max,
            currency=currency,
            experience_level=experience_level_from_years(min_years)
            or guess_experience_level(title, description),
            description=description,
            requirements=tags,
            skills=skills,
            source=self.source,
            source_url=source_url,
            posted_date=parse_date(raw.get("createdDate")),
            company_logo=raw.get("logoPathV3") or raw.get("logoPath"),
            metadata=job_metadata(
                "naukri",
                external or source_url,
                easy_apply=False,
                naukri_id=raw.get("jobId"),
                experience=placeholders.get("experience"),
                salary_label=placeholders.get("salary"),
            ),
        )
