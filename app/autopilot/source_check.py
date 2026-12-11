"""Check every configured job source once and report what happened.

`fetch_jobs()` deliberately swallows failures so one broken board never stops
a run. That is right for runs and wrong for setup: when a board returns
nothing you need to know whether it was blocked, missing an API key, or just
had no matches. This runs each source's `_fetch()` directly with a small
limit and one page, and returns a row per source for the dashboard.
"""

import asyncio
import time
from typing import Any

import httpx
from loguru import logger

from app.autopilot.config import AutopilotConfig
from app.job_discovery.models import JobSearchQuery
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
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 404:
            return "not_found", f"Not found (404). Check the board token or URL. {exc}"
        return "http_error", f"HTTP {code}. {exc}"
    if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
        return "network", f"Could not reach the site: {text}"
    return "error", text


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
    if providers is None:
        from app.autopilot.service import _build_providers

        providers = _build_providers(config)
    if not providers:
        return []
    query = config.query.model_copy(update={"limit": _SAMPLE_LIMIT})
    # Different boards run in parallel; each board is still one request at a time.
    return list(await asyncio.gather(*(_check_one(p, query) for p in providers)))
