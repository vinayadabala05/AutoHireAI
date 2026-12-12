"""Shared plumbing for job-board providers that are not one company's ATS.

`BaseJobProvider` was designed around per-company boards (one
`board_token`, one GET, every posting). Keyword-search boards (LinkedIn,
Naukri, Foundit, Unstop, JSearch, Adzuna) and the newer company ATS
integrations (Workday, SmartRecruiters) need more: several pages per search,
custom headers or POST bodies, a polite delay between requests, a hard page
cap, and *never* failing the whole autopilot run when a board blocks us.
`ResilientJobProvider` adds exactly that, while still satisfying the
`BaseJobProvider` contract, so `JobMonitor`, `BoardStampingProvider` and
`JobDiscoveryService` treat these providers like any other.

Contract every subclass honours (other modules rely on it):

- `metadata["board"]`: one of `BOARD_NAMES` (the board the posting was read
  from, e.g. `indeed` for a JSearch result published on Indeed).
- `metadata["apply_url"]`: the best known application URL.
- `metadata["easy_apply"]`: `True` only when the board itself says the job
  takes a one-click / easy apply, otherwise `False`.
"""

import asyncio
import re
from abc import abstractmethod
from datetime import UTC, datetime
from typing import Any, ClassVar

import httpx
from loguru import logger
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.job_discovery.exceptions import ProviderFetchError
from app.job_discovery.models import DiscoveredJob, JobSearchQuery
from app.job_discovery.providers.base import BaseJobProvider
from app.models.enums import ExperienceLevel

BOARD_NAMES: frozenset[str] = frozenset(
    {
        "linkedin",
        "naukri",
        "foundit",
        "unstop",
        "indeed",
        "glassdoor",
        "ziprecruiter",
        "adzuna",
        "workday",
        "smartrecruiters",
        "greenhouse",
        "lever",
        "ashby",
        "workable",
        "company_site",
        "other",
    }
)

# An honest desktop-browser User-Agent: these endpoints serve the same public
# data a logged-out visitor's browser gets, and reject obviously scripted UAs.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_MAX_PAGES = 3
DEFAULT_PAGE_DELAY_SECONDS = 1.5
# On HTTP 429 ("too many requests") wait and try again, like a person would.
# Waits are Retry-After when the board sends it (capped), else these.
RATE_LIMIT_WAITS_SECONDS = (10.0, 30.0)
MAX_RETRY_AFTER_SECONDS = 60.0

# Status codes boards use to say "you are blocked / rate limited"
# (LinkedIn answers 999 to traffic it considers automated).
_BLOCK_STATUSES = frozenset({401, 403, 429, 999})
_CAPTCHA_PATTERN = re.compile(
    r"captcha|cf-challenge|challenge-platform|are you a robot|unusual traffic|"
    r"authwall|access denied",
    re.IGNORECASE,
)


class JobBoardSettings(BaseSettings):
    """API keys for the commercial job-search APIs, read from env / `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore"
    )

    jsearch_api_key: str | None = Field(default=None, validation_alias="JSEARCH_API_KEY")
    adzuna_app_id: str | None = Field(default=None, validation_alias="ADZUNA_APP_ID")
    adzuna_app_key: str | None = Field(default=None, validation_alias="ADZUNA_APP_KEY")


def job_board_settings() -> JobBoardSettings:
    return JobBoardSettings()


class BlockedError(ProviderFetchError):
    """The board answered with a block, rate limit, login wall or captcha page."""


def job_metadata(
    board: str, apply_url: str | None, *, easy_apply: bool = False, **extra: Any
) -> dict[str, Any]:
    """Build a metadata dict that always satisfies the board/apply_url contract."""
    if board not in BOARD_NAMES:
        board = "other"
    return {**extra, "board": board, "apply_url": apply_url, "easy_apply": bool(easy_apply)}


class ResilientJobProvider(BaseJobProvider):
    """Base for providers that page through results and must never crash a run.

    Subclasses implement `_fetch()`; `fetch_jobs()` wraps it so any failure
    (HTTP error, block, captcha page, missing key, unexpected payload) is
    logged and turned into an empty list, leaving the other boards running.
    """

    board_name: ClassVar[str] = "other"

    def __init__(
        self,
        board_token: str = "",
        *,
        keywords: list[str] | None = None,
        locations: list[str] | None = None,
        limit: int | None = None,
        max_pages: int | None = None,
        options: dict[str, Any] | None = None,
        timeout_seconds: float = 15.0,
        page_delay_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        company_name: str | None = None,
    ) -> None:
        super().__init__(board_token or self.board_name, timeout_seconds)
        self.keywords = list(keywords or [])
        self.locations = list(locations or [])
        self.limit = limit
        self.options = dict(options or {})
        self.max_pages = max(
            1, int(max_pages or self.options.get("max_pages") or DEFAULT_MAX_PAGES)
        )
        delay = (
            page_delay_seconds
            if page_delay_seconds is not None
            else self.options.get("page_delay_seconds", DEFAULT_PAGE_DELAY_SECONDS)
        )
        self.page_delay_seconds = max(0.0, float(delay))
        self.company_name = company_name
        self._transport = transport
        self._requests_made = 0

    # -- query helpers ---------------------------------------------------

    def effective_keywords(self, query: JobSearchQuery) -> list[str]:
        return self.keywords or list(query.keywords)

    def effective_locations(self, query: JobSearchQuery) -> list[str]:
        return self.locations or list(query.locations)

    def effective_limit(self, query: JobSearchQuery) -> int:
        return self.limit or query.limit

    def search_terms(self, query: JobSearchQuery) -> list[tuple[str, str]]:
        """Every (keyword, location) pair to search; empty strings mean "any".

        Each configured keyword is searched separately (boards AND the words of
        one query together, so "python, java" would find almost nothing).
        """
        keywords = self.effective_keywords(query) or [""]
        locations = self.effective_locations(query) or [""]
        return [(k, loc) for k in keywords for loc in locations]

    def passthrough(self, keys: tuple[str, ...]) -> dict[str, Any]:
        """The subset of `options` that maps 1:1 onto the board's query parameters."""
        return {key: self.options[key] for key in keys if key in self.options}

    # -- contract --------------------------------------------------------

    async def fetch_jobs(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        try:
            jobs = await self._fetch(query)
        except Exception as exc:  # never let one board stop the run
            logger.warning(
                "Job board '{}' failed, skipping it this run: {}: {}",
                self.provider_name.value,
                type(exc).__name__,
                exc,
            )
            return []
        return _dedupe_by_url(jobs)[: self.effective_limit(query)]

    @abstractmethod
    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        """Fetch and parse postings. May raise; `fetch_jobs` contains failures."""

    # -- HTTP --------------------------------------------------------------

    async def _pause(self) -> None:
        """Polite delay between consecutive requests to the same board."""
        if self._requests_made and self.page_delay_seconds:
            await asyncio.sleep(self.page_delay_seconds)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> httpx.Response:
        attempts = len(RATE_LIMIT_WAITS_SECONDS)
        for attempt in range(attempts + 1):
            response = await self._send(method, url, params, headers, json_body)
            if response.status_code != 429 or attempt == attempts:
                break
            wait = self._rate_limit_wait(response, attempt)
            logger.info(
                "{} asked us to slow down (HTTP 429); waiting {:.0f}s before retrying.",
                self.provider_name.value,
                wait,
            )
            await asyncio.sleep(wait)
        if response.status_code in _BLOCK_STATUSES:
            raise BlockedError(
                f"{self.provider_name.value} refused the request (HTTP {response.status_code})"
            )
        if response.status_code >= 400:
            raise ProviderFetchError(
                f"{self.provider_name.value} returned HTTP {response.status_code} for {url}"
            )
        return response

    def _rate_limit_wait(self, response: httpx.Response, attempt: int) -> float:
        """Seconds to wait after a 429. No waiting when delays are off (tests)."""
        if not self.page_delay_seconds:
            return 0.0
        retry_after = response.headers.get("retry-after", "")
        if retry_after.strip().isdigit():
            return min(float(retry_after), MAX_RETRY_AFTER_SECONDS)
        return RATE_LIMIT_WAITS_SECONDS[attempt]

    async def _send(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None,
        json_body: Any,
    ) -> httpx.Response:
        await self._pause()
        self._requests_made += 1
        request_headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
            **(headers or {}),
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                transport=self._transport,
                follow_redirects=True,
            ) as client:
                response = await client.request(
                    method, url, params=params, headers=request_headers, json=json_body
                )
        except httpx.HTTPError as exc:
            raise ProviderFetchError(
                f"{self.provider_name.value} request failed ({type(exc).__name__}): {exc}"
            ) from exc
        return response

    async def _request_json(self, method: str, url: str, **kwargs: Any) -> Any:
        response = await self._request(method, url, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            if _CAPTCHA_PATTERN.search(response.text[:5000]):
                raise BlockedError(
                    f"{self.provider_name.value} served a captcha/login page instead of JSON"
                ) from exc
            raise ProviderFetchError(
                f"{self.provider_name.value} returned non-JSON content"
            ) from exc

    async def _request_html(self, url: str, *, expect: str | None = None, **kwargs: Any) -> str:
        """GET an HTML page; raise `BlockedError` for a captcha/login wall.

        `expect` is a marker every genuine page contains; when it is present
        the page is trusted even if a posting happens to mention e.g. "captcha".
        """
        response = await self._request("GET", url, **kwargs)
        text = response.text
        if (expect is None or expect not in text) and _CAPTCHA_PATTERN.search(text[:20000]):
            raise BlockedError(f"{self.provider_name.value} served a captcha/login page")
        return text


def parse_date(value: object) -> datetime | None:
    """Parse epoch seconds/milliseconds or an ISO-8601 string; `None` if unparseable."""
    if isinstance(value, bool) or value is None or value == "":
        return None
    if isinstance(value, int | float):
        seconds = value / 1000 if value > 10_000_000_000 else value
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return parse_date(int(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


_YEARS_RANGE = re.compile(r"(\d+)\s*(?:-|to|–)?\s*(\d+)?\s*\+?\s*y", re.IGNORECASE)
_LAKHS_RANGE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:-|to|–)\s*(\d+(?:\.\d+)?)\s*(lacs?|lakhs?|lpa|l\b)", re.IGNORECASE
)


def experience_level_from_years(min_years: float | None) -> ExperienceLevel | None:
    """Map a posting's minimum years of experience to an `ExperienceLevel`."""
    if min_years is None:
        return None
    if min_years < 1:
        return ExperienceLevel.ENTRY
    if min_years < 3:
        return ExperienceLevel.JUNIOR
    if min_years < 6:
        return ExperienceLevel.MID
    if min_years < 10:
        return ExperienceLevel.SENIOR
    return ExperienceLevel.LEAD


def min_years_from_text(text: str | None) -> float | None:
    """`"3-6 Yrs"` -> 3.0; `None` when no year count is present."""
    match = _YEARS_RANGE.search(text or "")
    return float(match.group(1)) if match else None


def salary_from_lakhs(text: str | None) -> tuple[float | None, float | None, str | None]:
    """Parse Indian "10-15 Lacs PA" style ranges into absolute INR."""
    match = _LAKHS_RANGE.search(text or "")
    if not match:
        return None, None, None
    low, high = float(match.group(1)) * 100_000, float(match.group(2)) * 100_000
    return min(low, high), max(low, high), "INR"


def as_float(value: object) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        number = float(str(value).replace(",", ""))
    except ValueError:
        return None
    return number if number > 0 else None


def _dedupe_by_url(jobs: list[DiscoveredJob]) -> list[DiscoveredJob]:
    seen: set[str] = set()
    unique: list[DiscoveredJob] = []
    for job in jobs:
        key = job.source_url.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    return unique
