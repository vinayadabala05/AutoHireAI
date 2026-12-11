"""Account safety for job boards.

`BoardSafetyGuard` enforces, per board:

- one application at a time (`async with guard.slot(board)`),
- a randomized pause between actions (`await guard.pause()`),
- a daily cap (`check()` refuses once reached; counted via `record_attempt()`),
- a back-off after a rate-limit / captcha / security-check page
  (`record_block()`; `check()` refuses until it expires).

Usage counts and back-offs persist in `data/autopilot/board_usage.json`, so
restarts don't reset them. `detect_block()` recognizes block pages; nothing
here ever tries to solve a captcha.
"""

import asyncio
import json
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger
from playwright.async_api import Page

from app.browser_automation.boards import BoardApplySettings

# Selectors for *visible* captcha challenges / challenge pages. Invisible
# reCAPTCHA (the corner badge many ATS forms carry) is deliberately not matched.
BLOCK_SELECTORS: list[str] = [
    "iframe[src*='recaptcha'][src*='bframe']",
    "iframe[src*='recaptcha/api2/anchor']:not([src*='size=invisible'])",
    "iframe[src*='recaptcha/enterprise/anchor']:not([src*='size=invisible'])",
    "iframe[src*='hcaptcha.com'][src*='checkbox']",
    "iframe[src*='challenges.cloudflare.com']",
    "iframe[src*='arkoselabs']",
    "#challenge-form",
    "#captcha-internal",
]
# Visible-text patterns of rate-limit / security pages.
BLOCK_TEXT = re.compile(
    r"unusual activity|security (check|verification)|verify (that )?you(\'re| are) (a )?human"
    r"|are you a robot|too many requests|rate limit exceeded|been rate[- ]limited"
    r"|temporarily (blocked|restricted)|let'?s do a quick security check|complete the captcha"
    r"|you(\'ve| have) reached the (daily |weekly )?(limit|maximum)",
    re.IGNORECASE,
)

Sleeper = Callable[[float], Awaitable[None]]


async def detect_block(page: Page) -> str | None:
    """A short reason if the page is a captcha / rate-limit / security page, else `None`."""
    for selector in BLOCK_SELECTORS:
        try:
            locator = page.locator(selector)
            if await locator.count() > 0 and await _visible(locator):
                return f"captcha or security check on page ({selector})"
        except Exception:
            continue
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        body = await page.evaluate(
            "() => (document.body && document.body.innerText || '').slice(0, 4000)"
        )
    except Exception:
        body = ""
    match = BLOCK_TEXT.search(f"{title}\n{body or ''}")
    if match:
        return f"page says '{match.group(0)}'"
    return None


async def _visible(locator) -> bool:  # noqa: ANN001
    try:
        return bool(await locator.first.is_visible())
    except Exception:
        return True


class BoardSafetyGuard:
    def __init__(
        self,
        settings: BoardApplySettings,
        usage_path: Path | str,
        *,
        sleep: Sleeper = asyncio.sleep,
        rng: random.Random | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._path = Path(usage_path)
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._clock = clock
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def slot(self, board: str | None) -> AsyncIterator[None]:
        """Only one application at a time per board."""
        lock = self._locks.setdefault(board or "_site", asyncio.Lock())
        async with lock:
            yield

    def is_busy(self, board: str) -> bool:
        lock = self._locks.get(board)
        return bool(lock and lock.locked())

    async def pause(self) -> float:
        """Sleep a random 2-6 s (configurable) between actions, like a person would."""
        seconds = self._rng.uniform(
            self._settings.min_delay_seconds, self._settings.max_delay_seconds
        )
        if seconds > 0:
            await self._sleep(seconds)
        return seconds

    def check(self, board: str | None) -> tuple[str, str] | None:
        """`(status, reason)` if `board` must not be used right now, else `None`.

        status is `"blocked"` (backing off) or `"deferred"` (daily cap reached).
        """
        if not board:
            return None
        until = self.blocked_until(board)
        if until is not None:
            return "blocked", f"{board} is backing off until {until:%H:%M} UTC after a block page"
        cap = self._settings.daily_cap(board)
        used = self.used_today(board)
        if cap and used >= cap:
            return "deferred", f"daily cap for {board} reached ({used}/{cap}); retry tomorrow"
        return None

    def used_today(self, board: str) -> int:
        return int(self._load().get("days", {}).get(self._today(), {}).get(board, 0))

    def remaining_today(self, board: str) -> int | None:
        cap = self._settings.daily_cap(board)
        return None if not cap else max(cap - self.used_today(board), 0)

    def record_attempt(self, board: str | None) -> None:
        if not board:
            return
        data = self._load()
        days = data.setdefault("days", {})
        today = days.setdefault(self._today(), {})
        today[board] = int(today.get(board, 0)) + 1
        # keep a week of history, no more
        for day in sorted(days)[:-7]:
            days.pop(day, None)
        self._save(data)

    def record_block(self, board: str | None) -> datetime | None:
        if not board:
            return None
        until = self._clock() + timedelta(minutes=self._settings.backoff_minutes)
        data = self._load()
        data.setdefault("blocked_until", {})[board] = until.isoformat()
        self._save(data)
        logger.warning("{} showed a block page; backing off until {}.", board, until)
        return until

    def blocked_until(self, board: str) -> datetime | None:
        raw = self._load().get("blocked_until", {}).get(board)
        if not raw:
            return None
        until = datetime.fromisoformat(raw)
        return until if until > self._clock() else None

    def _today(self) -> str:
        return self._clock().date().isoformat()

    def _load(self) -> dict:
        if not self._path.exists():
            return {}
        try:
            return json.loads(self._path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data, indent=2), encoding="utf-8")
