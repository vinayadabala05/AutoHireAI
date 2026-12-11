"""Check every configured job source once and report what happened.

`fetch_jobs()` deliberately swallows failures so one broken board never stops
a run. That is right for runs and wrong for setup: when a board returns
nothing you need to know whether it was blocked, missing an API key, or just
had no matches. This runs each source's `_fetch()` directly with a small
limit and one page, and returns a row per source for the dashboard.
"""

import asyncio
import re
import time
from typing import Any

import httpx
from loguru import logger

from app.autopilot.config import AutopilotConfig, CompanyBoard
from app.job_discovery.models import JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import BaseJobProvider
from app.job_discovery.providers.search_base import BlockedError, ResilientJobProvider

_PER_SOURCE_TIMEOUT = 60.0
_SAMPLE_LIMIT = 5


def _label(provider: BaseJobProvider) -> str:
    name = provider.provider_name.value
    keywords = getattr(provider, "keywords", None)
    if keywords:
        where = ", ".join(getattr(provider, "locations", []) or []) or "any location"
        return f"{name}: {', '.join(keywords)} ({where})"
    company = getattr(provider, "company_name", None) or provider.board_token
    return f"{name}: {company}"


def _classify(exc: BaseException) -> tuple[str, str]:
    text = f"{type(exc).__name__}: {exc}"
    lowered = text.lower()
    if isinstance(exc, BlockedError):
        return "blocked", f"The site blocked the request or showed a captcha/login page. {exc}"
    if "api_key" in lowered or "app_id" in lowered or "not configured" in lowered:
        return "missing_key", str(exc)
    code = _status_code(exc)
    if code == 429 or "429" in lowered:
        return "rate_limited", (
            "The site is limiting requests from your connection right now (HTTP 429). "
            "Wait 15 to 30 minutes and check again; normal runs pause between requests."
        )
    if code in (401, 403, 406):
        return "blocked", (
            f"The site refused automated requests (HTTP {code}). This board protects its "
            "search from tools; its jobs may still arrive through JSearch or another board."
        )
    if code == 404:
        return "not_found", (
            "Not found (404). The board name or link is wrong: open the company's job list "
            "in your browser and copy the link from the address bar."
        )
    if code == 422:
        return "http_error", (
            "The site rejected the search (HTTP 422). Copy the career-site link again from "
            "the company's job list page."
        )
    if code:
        return "http_error", f"HTTP {code}. {exc}"
    if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
        return "network", f"Could not reach the site: {text}"
    return "error", text


def _status_code(exc: BaseException) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    match = re.search(r"\b(?:HTTP|returned HTTP|status)\s*(\d{3})\b", str(exc))
    if match:
        return int(match.group(1))
    match = re.search(r"'(\d{3}) [A-Z][a-z]", str(exc))
    return int(match.group(1)) if match else None


def _missing_key(provider: BaseJobProvider) -> str | None:
    """Keyword sources that silently return nothing without an API key."""
    from app.job_discovery.providers.search_base import job_board_settings

    name = provider.provider_name
    settings = job_board_settings()
    if name is JobProviderName.JSEARCH and not (
        getattr(provider, "_api_key", None) or settings.jsearch_api_key
    ):
        return (
            "No JSEARCH_API_KEY in .env. JSearch brings Indeed, Glassdoor and Google Jobs "
            "results: get a free key at rapidapi.com (search 'JSearch'), add "
            "JSEARCH_API_KEY=<key> to .env and restart."
        )
    if name is JobProviderName.ADZUNA and not (
        (getattr(provider, "_app_id", None) or settings.adzuna_app_id)
        and (getattr(provider, "_app_key", None) or settings.adzuna_app_key)
    ):
        return (
            "No ADZUNA_APP_ID / ADZUNA_APP_KEY in .env. Get free keys at "
            "developer.adzuna.com, add them to .env and restart."
        )
    return None


def _problem_row(board: CompanyBoard, problem: str) -> dict[str, Any]:
    return {
        "source": board.provider.value,
        "label": f"{board.provider.value}: {board.company_name or board.locator}",
        "ok": False,
        "jobs": 0,
        "sample": [],
        "kind": "wrong_setup",
        "message": problem,
        "seconds": 0.0,
    }


async def _check_one(provider: BaseJobProvider, query: JobSearchQuery) -> dict[str, Any]:
    row: dict[str, Any] = {
        "source": provider.provider_name.value,
        "label": _label(provider),
        "ok": False,
        "jobs": 0,
        "sample": [],
        "kind": None,
        "message": "",
        "seconds": 0.0,
    }
    started = time.monotonic()
    missing = _missing_key(provider)
    if missing:
        row["kind"], row["message"] = "missing_key", missing
        return row
    try:
        if isinstance(provider, ResilientJobProvider):
            provider.max_pages = 1
            provider.limit = _SAMPLE_LIMIT
            fetch = provider._fetch(query)
        else:
            fetch = provider.fetch_jobs(query)
        jobs = await asyncio.wait_for(fetch, timeout=_PER_SOURCE_TIMEOUT)
        row["jobs"] = len(jobs)
        row["sample"] = [
            {
                "title": j.title,
                "company": j.company,
                "location": j.location,
                "url": j.source_url,
                "has_description": len(j.description or "") > 200,
            }
            for j in jobs[:_SAMPLE_LIMIT]
        ]
        row["ok"] = True
        if jobs:
            row["kind"] = "ok"
            row["message"] = f"{len(jobs)} job(s) in a one-page sample."
        else:
            row["kind"] = "empty"
            row["message"] = (
                "Reached the site but found no jobs. Try broader keywords; if a broad "
                "search is also empty, the site's format may have changed."
            )
    except TimeoutError:
        row["kind"], row["message"] = "timeout", f"No answer within {_PER_SOURCE_TIMEOUT:.0f}s."
    except Exception as exc:  # noqa: BLE001 - reporting every failure is the point
        row["kind"], row["message"] = _classify(exc)
        logger.info("Source check {}: {}", row["label"], row["message"])
    row["seconds"] = round(time.monotonic() - started, 1)
    return row


async def check_sources(
    config: AutopilotConfig, providers: list[BaseJobProvider] | None = None
) -> list[dict[str, Any]]:
    """One row per configured company board and keyword search."""
    problems: list[dict[str, Any]] = []
    if providers is None:
        from app.autopilot.service import _build_providers

        problems = [
            _problem_row(board, problem)
            for board in config.companies
            if (problem := board.setup_problem())
        ]
        providers = _build_providers(config)  # skips the entries above
    if not providers:
        return problems
    query = config.query.model_copy(update={"limit": _SAMPLE_LIMIT})
    # Different boards run in parallel; each board is still one request at a time.
    checked = await asyncio.gather(*(_check_one(p, query) for p in providers))
    return problems + list(checked)
