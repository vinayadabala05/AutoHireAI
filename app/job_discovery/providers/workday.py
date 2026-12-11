"""Workday career-site provider (one company per provider).

Workday career sites (`https://{tenant}.wd{N}.myworkdayjobs.com/{site}`) are
single-page apps backed by a public JSON "CXS" API:

- list: `POST https://{host}/wday/cxs/{tenant}/{site}/jobs` with
  `{"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "..."}` ->
  `{"total": N, "jobPostings": [{"title", "externalPath", "locationsText",
  "postedOn": "Posted 3 Days Ago", "bulletFields": [...]}]}`
- detail: `GET https://{host}/wday/cxs/{tenant}/{site}{externalPath}` ->
  `{"jobPostingInfo": {"jobDescription" (HTML), "timeType", "startDate",
  "remoteType", "externalUrl", ...}, "hiringOrganization": {"name"}}`

Configure with the career-site URL exactly as it appears in the browser,
e.g. `https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite`
(the `wd3.myworkdaysite.com/recruiting/{tenant}/{site}` variant also works).
Workday caps `limit` at 20 per request; pages are fetched up to the page cap.
Verified only against mocked responses.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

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
from app.models.enums import EmploymentType, JobSource, RemoteType

PAGE_SIZE = 20
_LOCALE = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")
_DAYS_AGO = re.compile(r"(\d+)\+?\s*days?\s*ago", re.IGNORECASE)
_TIME_TYPES = {
    "full time": EmploymentType.FULL_TIME,
    "full-time": EmploymentType.FULL_TIME,
    "part time": EmploymentType.PART_TIME,
    "part-time": EmploymentType.PART_TIME,
}
_REMOTE_TYPES = {
    "remote": RemoteType.REMOTE,
    "fully remote": RemoteType.REMOTE,
    "hybrid": RemoteType.HYBRID,
    "on-site": RemoteType.ONSITE,
    "onsite": RemoteType.ONSITE,
}


class WorkdaySite:
    """The pieces of a Workday career-site URL the CXS API needs."""

    def __init__(self, url: str) -> None:
        if not url.startswith("http"):
            url = f"https://{url}"
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        segments = [s for s in parsed.path.split("/") if s]
        if "myworkdayjobs.com" in host:
            if len(segments) >= 4 and segments[:2] == ["wday", "cxs"]:
                tenant, site = segments[2], segments[3]
            else:
                tenant = host.split(".")[0]
                rest = [s for s in segments if not _LOCALE.match(s)]
                if not rest:
                    raise ValueError(f"Workday URL has no career-site path: {url}")
                site = rest[0]
            self.public_base = f"https://{host}/{site}"
        elif "myworkdaysite.com" in host:
            if "recruiting" in segments:
                index = segments.index("recruiting")
            elif len(segments) >= 4 and segments[:2] == ["wday", "cxs"]:
                index = 1
            else:
                raise ValueError(f"Unrecognised Workday URL: {url}")
            try:
                tenant, site = segments[index + 1], segments[index + 2]
            except IndexError as exc:
                raise ValueError(f"Workday URL is missing tenant/site: {url}") from exc
            self.public_base = f"https://{host}/recruiting/{tenant}/{site}"
        else:
            raise ValueError(f"Not a Workday career-site URL: {url}")
        self.host, self.tenant, self.site = host, tenant, site
        self.api_base = f"https://{host}/wday/cxs/{tenant}/{site}"


def parse_posted_on(text: str | None, now: datetime | None = None) -> datetime | None:
    """`"Posted 3 Days Ago"` / `"Posted Today"` / `"Posted Yesterday"` -> datetime."""
    if not text:
        return None
    now = now or datetime.now(UTC)
    lowered = text.lower()
    if "today" in lowered:
        return now
    if "yesterday" in lowered:
        return now - timedelta(days=1)
    match = _DAYS_AGO.search(lowered)
    return now - timedelta(days=int(match.group(1))) if match else None


@register_provider(JobProviderName.WORKDAY)
class WorkdayProvider(ResilientJobProvider):
    """Fetches postings from one company's Workday career site."""

    board_name = "workday"

    def __init__(self, board_token: str, **kwargs: Any) -> None:
        kwargs.setdefault("max_pages", 5)
        super().__init__(board_token, **kwargs)
        self._site: WorkdaySite | None = None

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.WORKDAY

    @property
    def source(self) -> JobSource:
        return JobSource.COMPANY_SITE

    @property
    def site(self) -> WorkdaySite:
        if self._site is None:
            self._site = WorkdaySite(self.board_token)
        return self._site

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        site = self.site
        limit = self.effective_limit(query)
        postings: dict[str, dict[str, Any]] = {}
        for keyword in self.effective_keywords(query) or [""]:
            for page in range(self.max_pages):
                if len(postings) >= limit:
                    break
                body = {
                    "appliedFacets": self.options.get("appliedFacets", {}),
                    "limit": PAGE_SIZE,
                    "offset": page * PAGE_SIZE,
                    "searchText": keyword,
                }
                payload = await self._request_json(
                    "POST",
                    f"{site.api_base}/jobs",
                    json_body=body,
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                )
                raw = payload.get("jobPostings") if isinstance(payload, dict) else None
                if not raw:
                    break
                for posting in raw:
                    path = posting.get("externalPath") if isinstance(posting, dict) else None
                    if path and posting.get("title"):
                        postings.setdefault(path, posting)
                total = payload.get("total")
                if len(raw) < PAGE_SIZE or (
                    isinstance(total, int) and (page + 1) * PAGE_SIZE >= total
                ):
                    break

        selected = list(postings.values())[:limit]
        jobs: list[DiscoveredJob] = []
        fetch_details = self.options.get("fetch_details", True)
        for posting in selected:
            detail = await self._detail(posting["externalPath"]) if fetch_details else {}
            jobs.append(self._to_job(posting, detail))
        return jobs

    async def _detail(self, path: str) -> dict[str, Any]:
        try:
            payload = await self._request_json(
                "GET", f"{self.site.api_base}{path}", headers={"Accept": "application/json"}
            )
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _to_job(self, posting: dict[str, Any], detail: dict[str, Any]) -> DiscoveredJob:
        info = detail.get("jobPostingInfo") or {}
        title = info.get("title") or posting["title"]
        company = (
            self.company_name
            or (detail.get("hiringOrganization") or {}).get("name")
            or self.site.tenant.replace("-", " ").title()
        )
        url = info.get("externalUrl") or f"{self.site.public_base}{posting['externalPath']}"
        description = strip_html(info.get("jobDescription"))
        location = normalize_location(info.get("location") or posting.get("locationsText"))
        remote_label = str(info.get("remoteType") or posting.get("remoteType") or "").lower()
        salary_min, salary_max, currency = extract_salary_from_text(description)
        return DiscoveredJob(
            title=title,
            company=company,
            location=location,
            remote_type=_REMOTE_TYPES.get(remote_label)
            or guess_remote_type(title, location or "", description),
            salary_min=salary_min,
            salary_max=salary_max,
            currency=currency,
            employment_type=_TIME_TYPES.get(str(info.get("timeType") or "").lower()),
            experience_level=guess_experience_level(title, description),
            description=description,
            skills=extract_skills(title, description),
            source=self.source,
            source_url=url,
            posted_date=parse_date(info.get("startDate"))
            or parse_posted_on(posting.get("postedOn")),
            metadata=job_metadata(
                "workday",
                f"{url.rstrip('/')}/apply",
                easy_apply=False,
                workday_path=posting["externalPath"],
                workday_req_id=info.get("jobReqId")
                or next(iter(posting.get("bulletFields") or []), None),
            ),
        )
