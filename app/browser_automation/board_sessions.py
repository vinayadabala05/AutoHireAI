"""Logged-in job-board sessions, without ever storing a password.

`python -m app.autopilot connect linkedin` opens a *visible* Chromium with a
persistent profile under `data/sessions/linkedin/profile/`, on the board's
login page. You log in yourself (2FA, captcha and all). As soon as the
page shows you as logged in, the session's cookies are saved to
`data/sessions/linkedin/storage_state.json` (encrypted, see
`app.core.secure_store`), the window closes and the temporary browser
profile is deleted, so no second copy of the login stays on disk.

At apply time the dispatcher opens a context from that `storage_state`.
If the board shows you as logged out, the session is marked invalid and
the job is recorded as `needs_reconnect` rather than failing silently.

Workday is per company ("tenant"): `connect workday --url <tenant job URL>`
stores the session under `data/sessions/workday/<tenant>/`.

Login-detection selectors are best-effort and live in `BOARD_SPECS`.
"""

import asyncio
import json
import re
import shutil
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from playwright.async_api import BrowserContext, Page, async_playwright
from pydantic import BaseModel

from app.browser_automation.boards import Board
from app.core import secure_store


@dataclass(frozen=True)
class BoardSpec:
    login_url: str
    check_url: str
    logged_in_selector: str
    logged_in_url: str = ""  # regex on page.url meaning "logged in"
    auth_cookies: tuple[str, ...] = ()
    domains: tuple[str, ...] = field(default_factory=tuple)


# --- Selectors / URLs: best-effort, fix here when a board changes its markup ---
BOARD_SPECS: dict[str, BoardSpec] = {
    Board.LINKEDIN: BoardSpec(
        login_url="https://www.linkedin.com/login",
        check_url="https://www.linkedin.com/feed/",
        logged_in_selector=(
            "img.global-nav__me-photo, "
            ".global-nav__me, "
            "#global-nav .global-nav__primary-link-me-menu-trigger"
        ),
        logged_in_url=r"linkedin\.com/(feed|jobs|mynetwork|in/)",
        auth_cookies=("li_at",),
        domains=("linkedin.com",),
    ),
    Board.NAUKRI: BoardSpec(
        login_url="https://www.naukri.com/nlogin/login",
        check_url="https://www.naukri.com/mnjuser/homepage",
        logged_in_selector=(
            ".nI-gNb-drawer__icon, .nI-gNb-info, a[href*='mnjuser/profile'], .view-profile-wrapper"
        ),
        logged_in_url=r"naukri\.com/mnjuser/",
        domains=("naukri.com",),
    ),
    Board.INDEED: BoardSpec(
        login_url="https://secure.indeed.com/auth",
        check_url="https://myjobs.indeed.com/",
        logged_in_selector=(
            "[data-gnav-element-name='AccountMenu'], #AccountMenu, a[href*='myjobs.indeed.com']"
        ),
        logged_in_url=r"myjobs\.indeed\.com|profile\.indeed\.com",
        domains=("indeed.com",),
    ),
    Board.FOUNDIT: BoardSpec(
        login_url="https://www.foundit.in/rio/login",
        check_url="https://www.foundit.in/seeker/dashboard",
        logged_in_selector=(
            ".userName, [class*='profileName'], a[href*='/seeker/profile'], .user-profile"
        ),
        logged_in_url=r"foundit\.[a-z.]+/seeker/",
        domains=("foundit.in", "foundit.sg", "foundit.my"),
    ),
    Board.GLASSDOOR: BoardSpec(
        login_url="https://www.glassdoor.com/profile/login_input.htm",
        check_url="https://www.glassdoor.com/member/home/index.htm",
        logged_in_selector=(
            "[data-test='user-profile-dropdown-trigger'], a[href*='/member/profile']"
        ),
        logged_in_url=r"glassdoor\.[a-z.]+/member/",
        domains=("glassdoor.com", "glassdoor.co.in"),
    ),
    Board.WORKDAY: BoardSpec(
        login_url="",  # per tenant: pass --url
        check_url="",
        logged_in_selector=(
            "[data-automation-id='utilityButtonSignOut'], "
            "[data-automation-id='accountSettingsButton'], "
            "[data-automation-id='navigationItem-Sign Out']"
        ),
        domains=("myworkdayjobs.com", "myworkdaysite.com"),
    ),
}


class ConnectState(StrEnum):
    IDLE = "idle"
    WAITING_FOR_LOGIN = "waiting_for_login"
    CONNECTED = "connected"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ConnectStatus(BaseModel):
    board: str
    state: ConnectState = ConnectState.IDLE
    message: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None


class BoardSessionInfo(BaseModel):
    board: str
    connected: bool
    valid: bool | None = None
    """True/False after a check; None when unknown."""
    reason: str = ""
    saved_at: datetime | None = None
    checked_online: bool = False
    storage_state_path: str | None = None


PersistentLauncher = Callable[[Path, bool], AbstractAsyncContextManager[BrowserContext]]
StateContextFactory = Callable[[Path], AbstractAsyncContextManager[BrowserContext]]


@asynccontextmanager
async def _playwright_persistent(
    profile_dir: Path, headless: bool
) -> AsyncIterator[BrowserContext]:
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir), headless=headless, viewport={"width": 1280, "height": 860}
        )
        try:
            yield context
        finally:
            with suppress(Exception):
                await context.close()


@asynccontextmanager
async def _playwright_state_context(storage_state: Path) -> AsyncIterator[BrowserContext]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            yield await browser.new_context(storage_state=load_storage_state(storage_state))
        finally:
            await browser.close()


def load_storage_state(path: Path) -> dict[str, Any] | None:
    """Decrypt a saved session for Playwright. None when missing or unreadable."""
    if not path.exists():
        return None
    try:
        state = secure_store.read_json(path, migrate=True)
    except (OSError, ValueError, secure_store.SecretStoreError) as exc:
        logger.warning("Saved session {} cannot be read: {}", path.parent.name, exc)
        return None
    return state if isinstance(state, dict) else None


async def looks_logged_in(page: Page, spec: BoardSpec) -> bool:
    try:
        if spec.logged_in_selector and await page.locator(spec.logged_in_selector).count() > 0:
            return True
    except Exception:
        return False
    url = getattr(page, "url", "") or ""
    return bool(spec.logged_in_url and re.search(spec.logged_in_url, url))


def workday_tenant(url: str) -> str:
    """`https://acme.wd5.myworkdayjobs.com/en-US/careers/job/...` -> `acme.wd5`."""
    host = (urlparse(url).hostname or "").lower()
    for suffix in (".myworkdayjobs.com", ".myworkdaysite.com"):
        if host.endswith(suffix):
            return host[: -len(suffix)] or "default"
    return re.sub(r"[^a-z0-9.]+", "_", host) or "default"


_STATUS: dict[str, ConnectStatus] = {}
_TASKS: dict[str, "asyncio.Task[ConnectStatus]"] = {}


class BoardSessionManager:
    def __init__(
        self,
        sessions_dir: Path | str,
        *,
        launcher: PersistentLauncher | None = None,
        state_context_factory: StateContextFactory | None = None,
        poll_seconds: float = 2.0,
    ) -> None:
        self.sessions_dir = Path(sessions_dir)
        self._launcher = launcher or _playwright_persistent
        self._state_contexts = state_context_factory or _playwright_state_context
        self._poll_seconds = poll_seconds

    # --- paths -------------------------------------------------------------
    def key(self, board: str, url: str | None = None) -> str:
        board = Board(board).value
        if board == Board.WORKDAY and url:
            return f"workday/{workday_tenant(url)}"
        return board

    def board_dir(self, key: str) -> Path:
        return self.sessions_dir / key

    def storage_state_path(self, key: str) -> Path:
        return self.board_dir(key) / "storage_state.json"

    def _meta_path(self, key: str) -> Path:
        return self.board_dir(key) / "meta.json"

    # --- connect -----------------------------------------------------------
    async def connect(
        self, board: str, *, url: str | None = None, timeout_seconds: float = 300
    ) -> ConnectStatus:
        """Open a visible browser on the login page and wait for you to log in."""
        board = Board(board).value
        spec = BOARD_SPECS[board]
        if board == Board.WORKDAY and not url:
            return self._set(board, ConnectState.FAILED, "Workday needs --url <company job URL>.")
        key = self.key(board, url)
        status_key = self._status_key(key)
        status = self._set(key, ConnectState.WAITING_FOR_LOGIN, "Log in in the browser window.")
        status.started_at = datetime.now(UTC)
        profile_dir = self.board_dir(key) / "profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            return await self._connect_in(profile_dir, key, status_key, spec, url, timeout_seconds)
        finally:
            # The browser profile holds its own copy of the cookies; the encrypted
            # storage_state is all we need, so remove the profile once the window closes.
            shutil.rmtree(profile_dir, ignore_errors=True)

    async def _connect_in(
        self,
        profile_dir: Path,
        key: str,
        status_key: str,
        spec: BoardSpec,
        url: str | None,
        timeout_seconds: float,
    ) -> ConnectStatus:
        try:
            async with self._launcher(profile_dir, False) as context:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(url or spec.login_url, wait_until="domcontentloaded")
                deadline = time.monotonic() + timeout_seconds
                while time.monotonic() < deadline:
                    for candidate in list(context.pages) or [page]:
                        if await looks_logged_in(candidate, spec):
                            await self._save(key, context)
                            return self._finish(
                                status_key, ConnectState.CONNECTED, "Session saved."
                            )
                    if not context.pages:
                        return self._finish(
                            status_key, ConnectState.CANCELLED, "Browser closed before login."
                        )
                    await asyncio.sleep(self._poll_seconds)
            return self._finish(
                status_key, ConnectState.TIMED_OUT, f"No login detected in {timeout_seconds:.0f}s."
            )
        except Exception as exc:
            logger.warning("Connect to {} failed: {}", key, exc)
            return self._finish(status_key, ConnectState.FAILED, str(exc))

    def start_connect(
        self, board: str, *, url: str | None = None, timeout_seconds: float = 300
    ) -> ConnectStatus:
        """Start `connect()` in the background (web API); poll `connect_status()`."""
        key = self.key(board, url)
        running = _TASKS.get(self._status_key(key))
        if running is not None and not running.done():
            return self.connect_status(board, url=url)
        _TASKS[self._status_key(key)] = asyncio.get_running_loop().create_task(
            self.connect(board, url=url, timeout_seconds=timeout_seconds)
        )
        return self._set(key, ConnectState.WAITING_FOR_LOGIN, "Log in in the browser window.")

    def connect_status(self, board: str, *, url: str | None = None) -> ConnectStatus:
        key = self.key(board, url)
        status = _STATUS.get(self._status_key(key))
        if status is not None:
            return status
        state = ConnectState.CONNECTED if self.has_session(key) else ConnectState.IDLE
        return ConnectStatus(board=key, state=state)

    def disconnect(self, board: str, *, url: str | None = None) -> bool:
        """Delete the saved session and browser profile for `board`."""
        key = self.key(board, url)
        directory = self.board_dir(key)
        _STATUS.pop(self._status_key(key), None)
        if not directory.exists():
            return False
        if key == Board.WORKDAY:
            # keep accounts.json (generated Workday passwords); drop sessions only
            for child in directory.iterdir():
                if child.name != "accounts.json":
                    shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink()
            return True
        shutil.rmtree(directory, ignore_errors=True)
        return True

    # --- validity ----------------------------------------------------------
    def load_state(self, key: str) -> dict[str, Any] | None:
        """The decrypted storage_state for Playwright, or None."""
        return load_storage_state(self.storage_state_path(key))

    def has_session(self, key: str) -> bool:
        if not self.storage_state_path(key).exists():
            return False
        return self._meta(key).get("valid", True) is not False

    def mark_invalid(self, key: str, reason: str) -> None:
        meta = self._meta(key)
        meta.update(valid=False, invalid_reason=reason, checked_at=datetime.now(UTC).isoformat())
        self._write_meta(key, meta)

    async def refresh(self, key: str, context: BrowserContext) -> None:
        """Re-save cookies after a successful use (keeps sessions fresh)."""
        if self.storage_state_path(key).exists():
            await self._save(key, context)

    def offline_check(self, key: str) -> BoardSessionInfo:
        path = self.storage_state_path(key)
        info = BoardSessionInfo(board=key, connected=path.exists())
        if not path.exists():
            info.reason = "not connected"
            return info
        info.storage_state_path = str(path)
        meta = self._meta(key)
        if meta.get("connected_at"):
            info.saved_at = datetime.fromisoformat(meta["connected_at"])
        if meta.get("valid") is False:
            info.valid = False
            info.reason = meta.get("invalid_reason") or "marked expired"
            return info
        board = key.split("/", 1)[0]
        spec = BOARD_SPECS.get(board)
        cookies = _cookies(path)
        now = time.time()
        if spec and spec.domains:
            cookies = [c for c in cookies if any(d in c.get("domain", "") for d in spec.domains)]
        live = [c for c in cookies if c.get("expires", -1) in (-1, None) or c["expires"] > now]
        if not live:
            info.valid, info.reason = False, "no unexpired cookies"
        elif spec and spec.auth_cookies:
            names = {c.get("name") for c in live}
            missing = [name for name in spec.auth_cookies if name not in names]
            info.valid = not missing
            info.reason = f"auth cookie {missing[0]} expired" if missing else "auth cookie present"
        else:
            info.reason = "cookies present (not verified online)"
        return info

    async def online_check(self, key: str) -> BoardSessionInfo:
        """Open the board headless with the saved session and look for a logged-in page."""
        info = self.offline_check(key)
        board = key.split("/", 1)[0]
        spec = BOARD_SPECS.get(board)
        if not info.connected or spec is None or not spec.check_url:
            return info
        try:
            async with self._state_contexts(self.storage_state_path(key)) as context:
                page = await context.new_page()
                await page.goto(spec.check_url, wait_until="domcontentloaded")
                ok = await looks_logged_in(page, spec)
        except Exception as exc:
            info.reason = f"check failed: {exc}"
            return info
        info.valid, info.checked_online = ok, True
        info.reason = "logged in" if ok else "logged out: run connect again"
        meta = self._meta(key)
        meta.update(valid=ok, checked_at=datetime.now(UTC).isoformat())
        if not ok:
            meta["invalid_reason"] = "logged out at check"
        self._write_meta(key, meta)
        return info

    async def list_sessions(self, check_online: bool = False) -> list[BoardSessionInfo]:
        keys = [b.value for b in Board if b is not Board.WORKDAY]
        workday_dir = self.sessions_dir / Board.WORKDAY.value
        if workday_dir.exists():
            keys += [
                f"workday/{d.name}"
                for d in sorted(workday_dir.iterdir())
                if d.is_dir() and (d / "storage_state.json").exists()
            ]
        results = []
        for key in keys:
            if check_online and self.storage_state_path(key).exists():
                results.append(await self.online_check(key))
            else:
                results.append(self.offline_check(key))
        return results

    # --- internals ---------------------------------------------------------
    async def _save(self, key: str, context: BrowserContext) -> None:
        path = self.storage_state_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        state = await context.storage_state()
        secure_store.write_json(path, state)
        meta = self._meta(key)
        meta.setdefault("connected_at", datetime.now(UTC).isoformat())
        meta.update(valid=True, saved_at=datetime.now(UTC).isoformat())
        meta.pop("invalid_reason", None)
        self._write_meta(key, meta)

    def _meta(self, key: str) -> dict[str, Any]:
        path = self._meta_path(key)
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            return {}

    def _write_meta(self, key: str, meta: dict[str, Any]) -> None:
        path = self._meta_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    def _status_key(self, key: str) -> str:
        return f"{self.sessions_dir.resolve()}::{key}"

    def _set(self, key: str, state: ConnectState, message: str) -> ConnectStatus:
        status = ConnectStatus(board=key, state=state, message=message)
        _STATUS[self._status_key(key)] = status
        return status

    def _finish(self, status_key: str, state: ConnectState, message: str) -> ConnectStatus:
        status = _STATUS.get(status_key) or ConnectStatus(board=status_key.split("::")[-1])
        status.state, status.message = state, message
        status.finished_at = datetime.now(UTC)
        _STATUS[status_key] = status
        logger.info("Connect {}: {} ({})", status.board, state.value, message)
        return status


def _cookies(path: Path) -> list[dict[str, Any]]:
    try:
        return list(secure_store.read_json(path, migrate=True).get("cookies", []))
    except (OSError, ValueError, AttributeError, secure_store.SecretStoreError):
        return []
