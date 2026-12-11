"""Adzuna job search API provider (official, free API key).

`GET https://api.adzuna.com/v1/api/jobs/{country}/search/{page}?app_id=&app_key=
&what=&where=&results_per_page=` returns `{"count": N, "results": [...]}` with
`title`, `company.display_name`, `location.display_name`, a description
snippet, `redirect_url` (Adzuna's landing page, which forwards to the
original posting), `created`, `salary_min`/`salary_max` (sometimes
predicted - flagged in `salary_is_predicted`) and `contract_time`.

Keys come from `ADZUNA_APP_ID` / `ADZUNA_APP_KEY`; without them the provider
logs a warning and returns `[]`. Verified only against mocked responses.

Options (`BoardSearch.options`): `country` (default `in`; e.g. `gb`, `us`),
`results_per_page` (default 50), `max_days_old`, `sort_by` (`date|salary|relevance`),
`salary_min`, `full_time` (bool), `permanent` (bool).
"""

from typing import Any

from loguru import logger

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
    job_board_settings,
    job_metadata,
    parse_date,
)
from app.models.enums import EmploymentType, JobSource

SEARCH_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"
_CURRENCIES = {
    "in": "INR",
    "gb": "GBP",
    "us": "USD",
    "ca": "CAD",
    "au": "AUD",
    "nz": "NZD",
    "sg": "SGD",
    "za": "ZAR",
    "br": "BRL",
    "pl": "PLN",
    "ch": "CHF",
    "mx": "MXN",
}
_EUR_COUNTRIES = {"de", "fr", "nl", "it", "es", "at", "be"}
_PASSTHROUGH_OPTIONS = ("max_days_old", "sort_by", "salary_min")
_EMPLOYMENT = {
    "full_time": EmploymentType.FULL_TIME,
    "part_time": EmploymentType.PART_TIME,
}


@register_provider(JobProviderName.ADZUNA)
class AdzunaProvider(ResilientJobProvider):
    """Keyword search through the Adzuna API (needs ADZUNA_APP_ID / ADZUNA_APP_KEY)."""

    board_name = "adzuna"

    def __init__(
        self,
        *args: Any,
        app_id: str | None = None,
        app_key: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._app_id = app_id
        self._app_key = app_key

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.ADZUNA

    @property
    def source(self) -> JobSource:
        return JobSource.OTHER

    @property
    def country(self) -> str:
        return str(self.options.get("country", "in")).lower()

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        settings = job_board_settings()
        app_id = self._app_id or settings.adzuna_app_id
        app_key = self._app_key or settings.adzuna_app_key
        if not app_id or not app_key:
            logger.warning("Adzuna skipped: set ADZUNA_APP_ID and ADZUNA_APP_KEY to enable it.")
            return []
        limit = self.effective_limit(query)
        per_page = min(int(self.options.get("results_per_page", 50)), 50)
        jobs: list[DiscoveredJob] = []
        for keyword, location in self.search_terms(query):
            for page in range(1, self.max_pages + 1):
                if len(jobs) >= limit:
                    break
                params: dict[str, Any] = {
                    "app_id": app_id,
                    "app_key": app_key,
                    "results_per_page": per_page,
                    "content-type": "application/json",
                }
                if keyword:
                    params["what"] = keyword
                if location:
                    params["where"] = location
                params.update(self.passthrough(_PASSTHROUGH_OPTIONS))
                if self.options.get("full_time"):
                    params["full_time"] = 1
                if self.options.get("permanent"):
                    params["permanent"] = 1
                payload = await self._request_json(
                    "GET",
                    SEARCH_URL.format(country=self.country, page=page),
                    params=params,
                    headers={"Accept": "application/json"},
                )
                raw_jobs = payload.get("results") if isinstance(payload, dict) else None
                if not raw_jobs:
                    break
                jobs.extend(j for j in (self._parse_job(r) for r in raw_jobs) if j is not None)
                if len(raw_jobs) < per_page:
                    break
        return jobs

    def _parse_job(self, raw: dict[str, Any]) -> DiscoveredJob | None:
        title = strip_html(raw.get("title"))
        company = (raw.get("company") or {}).get("display_name")
        url = raw.get("redirect_url")
        if not title or not company or not url:
            return None
        location = normalize_location((raw.get("location") or {}).get("display_name"))
        description = strip_html(raw.get("description"))
        salary_min, salary_max = as_float(raw.get("salary_min")), as_float(raw.get("salary_max"))
        has_salary = salary_min is not None or salary_max is not None
        currency = _CURRENCIES.get(self.country) or (
            "EUR" if self.country in _EUR_COUNTRIES else None
        )
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=guess_remote_type(title, location or "", description),
            salary_min=salary_min,
            salary_max=salary_max,
            currency=currency if has_salary else None,
            employment_type=_EMPLOYMENT.get(str(raw.get("contract_time") or "")),
            experience_level=guess_experience_level(title, description),
            description=description,
            skills=extract_skills(title, description),
            source=self.source,
            source_url=url,
            posted_date=parse_date(raw.get("created")),
            metadata=job_metadata(
                "adzuna",
                url,
                easy_apply=False,
                adzuna_id=raw.get("id"),
                salary_is_predicted=str(raw.get("salary_is_predicted")) == "1",
                category=(raw.get("category") or {}).get("label"),
            ),
        )
