"""`AutoApplyEngine`: one job through a flow adapter, with every safety rule.

    route -> per-board slot (one at a time) -> back-off / daily cap check
          -> session present? -> page with the board's saved session
          -> adapter.run(ctx)  [-> handover to the company site adapter]
          -> review: wait for *your* Submit | submit: confirmation required
          -> status, screenshot, activity events, pending entry, usage count

The engine never raises for a normal outcome; it always returns an
`ApplyOutcome` whose `status` is a `SubmissionStatus`:

- `submitted`        confirmation seen (never set without one)
- `filled`           review mode, filled but not (yet) submitted by you
- `needs_answers`    required questions unanswered; saved as pending questions
- `needs_reconnect`  board session missing/expired; run `connect <board>`
- `blocked`          captcha / rate-limit page; the board backs off
- `deferred`         daily cap reached
- `unconfirmed`      Submit clicked, no confirmation seen
- `already_applied`  the board says you already applied
- `failed`           anything else (with a screenshot)
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from loguru import logger
from playwright.async_api import BrowserContext, Page
from pydantic import BaseModel, Field

from app.browser_automation.activity import ActivityLog, get_activity_log
from app.browser_automation.answers import (
    AIAnswerProvider,
    AnswerMemory,
    ScreeningAnswer,
    ScreeningAnswerer,
    ScreeningQuestion,
)
from app.browser_automation.board_sessions import BoardSessionManager
from app.browser_automation.boards import JOB_BOARDS, BoardApplySettings
from app.browser_automation.exceptions import BoardBlockedError, SessionExpiredError
from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.flows.generic import ClassicFlowAdapter
from app.browser_automation.models import (
    BrowserConfig,
    FormFieldType,
    FormFillOptions,
    PortalType,
    SubmissionStatus,
)
from app.browser_automation.pending import PendingStore
from app.browser_automation.playwright_manager import PlaywrightManager
from app.browser_automation.portal import get_portal_adapter
from app.browser_automation.routing import CLASSIC_PORTALS, Route, route_url
from app.browser_automation.safety import BoardSafetyGuard
from app.browser_automation.smart_filler import SmartFormFiller
from app.career_profile.models import CareerProfile
from app.job_discovery.models import DiscoveredJob

UploadFn = Callable[[Page, str, FormFieldType], Awaitable[bool]]

_FLOW_TO_STATUS: dict[FlowStatus, SubmissionStatus] = {
    FlowStatus.SUBMITTED: SubmissionStatus.SUBMITTED,
    FlowStatus.READY_FOR_REVIEW: SubmissionStatus.FILLED,
    FlowStatus.NEEDS_ANSWERS: SubmissionStatus.NEEDS_ANSWERS,
    FlowStatus.NEEDS_RECONNECT: SubmissionStatus.NEEDS_RECONNECT,
    FlowStatus.BLOCKED: SubmissionStatus.BLOCKED,
    FlowStatus.UNCONFIRMED: SubmissionStatus.UNCONFIRMED,
    FlowStatus.ALREADY_APPLIED: SubmissionStatus.ALREADY_APPLIED,
    FlowStatus.FAILED: SubmissionStatus.FAILED,
    FlowStatus.HANDOVER: SubmissionStatus.FAILED,
}
# Statuses kept in the pending store so `retry` can pick them up later.
_PENDING = {
    SubmissionStatus.NEEDS_ANSWERS,
    SubmissionStatus.NEEDS_RECONNECT,
    SubmissionStatus.BLOCKED,
    SubmissionStatus.DEFERRED,
}
# Statuses that count against the board's daily cap (an application went out or was staged).
_COUNTED = {SubmissionStatus.SUBMITTED, SubmissionStatus.FILLED, SubmissionStatus.UNCONFIRMED}
_MAX_HANDOVERS = 2


class PagePool(Protocol):
    async def new_page(self, session_key: str | None, headless: bool) -> Page: ...

    async def save_session(self, session_key: str, page: Page) -> None: ...

    async def close(self) -> None: ...


class BoardBrowserPool:
    """One Chromium per headless/headed flavour, one context per board session."""

    def __init__(self, sessions: BoardSessionManager, config: BrowserConfig | None = None) -> None:
        self._sessions = sessions
        self._config = config or BrowserConfig()
        self._managers: dict[bool, PlaywrightManager] = {}
        self._contexts: dict[tuple[str | None, bool], BrowserContext] = {}

    async def new_page(self, session_key: str | None, headless: bool) -> Page:
        key = (session_key, headless)
        if key not in self._contexts:
            manager = self._managers.get(headless)
            if manager is None:
                manager = PlaywrightManager(self._config.model_copy(update={"headless": headless}))
                self._managers[headless] = manager
            state = self._sessions.storage_state_path(session_key) if session_key else None
            self._contexts[key] = await manager.new_context(
                storage_state=str(state) if state and state.exists() else None
            )
        return await self._contexts[key].new_page()

    async def save_session(self, session_key: str, page: Page) -> None:
        with suppress(Exception):
            await self._sessions.refresh(session_key, page.context)

    async def close(self) -> None:
        for context in self._contexts.values():
            with suppress(Exception):
                await context.close()
        self._contexts.clear()
        for manager in self._managers.values():
            with suppress(Exception):
                await manager.stop()
        self._managers.clear()


@dataclass
class ApplyRequest:
    job_id: str
    job: DiscoveredJob
    route: Route
    profile: CareerProfile
    options: FormFillOptions
    global_submit: bool
    """The global run mode is `submit` (board modes can still force review)."""
    resume_path: Path | None = None
    cover_letter_path: Path | None = None
    upload_fn: UploadFn | None = None
    review_timeout_seconds: float = 600
    headless: bool = True


class ApplyOutcome(BaseModel):
    status: SubmissionStatus
    message: str = ""
    portal: PortalType
    board: str | None = None
    application_url: str | None = None
    answered: list[ScreeningAnswer] = Field(default_factory=list)
    unanswered: list[ScreeningQuestion] = Field(default_factory=list)
    screenshot_path: str | None = None
    handovers: list[str] = Field(default_factory=list)


class AutoApplyEngine:
    def __init__(
        self,
        settings: BoardApplySettings,
        data_dir: Path | str,
        *,
        sessions: BoardSessionManager | None = None,
        guard: BoardSafetyGuard | None = None,
        activity: ActivityLog | None = None,
        pending: PendingStore | None = None,
        memory: AnswerMemory | None = None,
        pages: PagePool | None = None,
        ai: AIAnswerProvider | None = None,
        review_poll_seconds: float = 3.0,
    ) -> None:
        data_dir = Path(data_dir)
        self.settings = settings
        self.sessions = sessions or BoardSessionManager(settings.resolve_sessions_dir(data_dir))
        self.guard = guard or BoardSafetyGuard(settings, data_dir / "board_usage.json")
        self.activity = activity or get_activity_log(data_dir / "activity.jsonl")
        self.pending = pending or PendingStore(data_dir / "pending.json")
        self.memory = memory or AnswerMemory(settings.resolve_answers_path(data_dir))
        self._pages = pages
        self.ai = ai if settings.ai_answers else None
        self._review_poll_seconds = review_poll_seconds
        self._screenshot_dir = data_dir / "screenshots"

    async def close(self) -> None:
        if self._pages is not None:
            await self._pages.close()
            self._pages = None

    def _page_pool(self) -> PagePool:
        if self._pages is None:
            self._pages = BoardBrowserPool(self.sessions)
        return self._pages

    async def apply(self, request: ApplyRequest) -> ApplyOutcome:
        route = request.route
        board = route.safety_board
        emit = self._emitter(request.job_id, board)
        await emit(
            "start",
            f"Applying to '{request.job.title}' at {request.job.company} via {route.portal.value}",
        )

        async with self.guard.slot(board):
            refusal = self.guard.check(board)
            if refusal is not None:
                status = SubmissionStatus(refusal[0])
                return await self._finish(request, route, status, refusal[1], emit)

            adapter = self._adapter(route.portal)
            session_key = route.session_board
            has_session = bool(session_key) and self.sessions.has_session(session_key)  # type: ignore[arg-type]
            if adapter.requires_login and not has_session:
                return await self._finish(
                    request,
                    route,
                    SubmissionStatus.NEEDS_RECONNECT,
                    f"No valid {session_key} session: run "
                    f"`python -m app.autopilot connect {session_key}`.",
                    emit,
                )

            submit = self.settings.should_submit(board, request.global_submit)
            headless = request.headless and submit
            pages = self._page_pool()
            page = await pages.new_page(session_key if has_session else None, headless)
            ctx = self._context(request, page, route.url, submit, emit)
            handovers: list[str] = []
            try:
                result = await adapter.run(ctx)
                current_board = board
                while result.status is FlowStatus.HANDOVER and len(handovers) < _MAX_HANDOVERS:
                    url = result.handover_url or ""
                    handovers.append(url)
                    next_route = route_url(url, route.board, generic=self.settings.generic_sites)
                    if next_route is None:
                        result = FlowResult(
                            FlowStatus.FAILED, f"No adapter for external site {url}"
                        )
                        break
                    adapter = self._adapter(next_route.portal)
                    current_board = next_route.safety_board
                    ctx.url = _application_url(next_route)
                    ctx.submit = self.settings.should_submit(current_board, request.global_submit)
                    result = await adapter.run(ctx)
                if result.status is FlowStatus.HANDOVER:
                    result = FlowResult(FlowStatus.FAILED, "Too many redirects to other sites.")
                if result.status is FlowStatus.READY_FOR_REVIEW:
                    result = await self._await_review(ctx, adapter, request, headless, emit)
            except BoardBlockedError as exc:
                blocked_board = board if board in JOB_BOARDS else None
                until = self.guard.record_block(blocked_board) if blocked_board else None
                note = f"; {blocked_board} paused until {until:%H:%M} UTC" if until else ""
                result = FlowResult(FlowStatus.BLOCKED, f"{exc}{note}. Not solved automatically.")
            except SessionExpiredError as exc:
                if session_key:
                    self.sessions.mark_invalid(session_key, str(exc))
                result = FlowResult(
                    FlowStatus.NEEDS_RECONNECT,
                    f"{exc} Run `python -m app.autopilot connect "
                    f"{session_key or route.portal.value}`.",
                )
            except Exception as exc:
                logger.exception("Auto-apply flow crashed")
                result = FlowResult(FlowStatus.FAILED, f"{type(exc).__name__}: {exc}")

            status = _FLOW_TO_STATUS[result.status]
            screenshot = await self._screenshot(ctx.page, request.job_id, status)
            if status in _COUNTED:
                self.guard.record_attempt(board)
            if has_session and status is not SubmissionStatus.NEEDS_RECONNECT:
                await pages.save_session(session_key, page)  # type: ignore[arg-type]
            application_url = getattr(ctx.page, "url", None) or route.url
            for open_page in {id(page): page, id(ctx.page): ctx.page}.values():
                with suppress(Exception):
                    await open_page.close()
            return await self._finish(
                request,
                route,
                status,
                result.message,
                emit,
                unanswered=result.unanswered or ctx.unanswered,
                answered=ctx.answered,
                screenshot=screenshot,
                handovers=handovers,
                application_url=application_url,
            )

    # --- helpers -----------------------------------------------------------
    def _adapter(self, portal: PortalType) -> FlowAdapter:
        adapter = get_portal_adapter(portal)
        if portal in CLASSIC_PORTALS or not isinstance(adapter, FlowAdapter):
            return ClassicFlowAdapter(adapter)
        return adapter

    def _context(
        self,
        request: ApplyRequest,
        page: Page,
        url: str,
        submit: bool,
        emit: Callable[[str, str], Awaitable[None]],
    ) -> ApplyContext:
        answerer = ScreeningAnswerer(
            request.profile,
            request.options,
            memory=self.memory,
            ai=self.ai,
            ai_min_confidence=self.settings.ai_min_confidence,
        )
        ctx = ApplyContext(
            page=page,
            job_id=request.job_id,
            job=request.job,
            url=url,
            profile=request.profile,
            options=request.options,
            filler=SmartFormFiller(answerer),
            submit=submit,
            resume_path=request.resume_path,
            cover_letter_path=request.cover_letter_path,
            pause_fn=self.guard.pause,
            emit_fn=emit,
            accounts_path=self.sessions.sessions_dir / "workday" / "accounts.json",
            account_email=self.settings.workday_email,
        )

        async def upload(selector: str, kind: FormFieldType) -> bool:
            if request.upload_fn is not None:
                return await request.upload_fn(ctx.page, selector, kind)
            path = (
                request.resume_path
                if kind is FormFieldType.RESUME_UPLOAD
                else request.cover_letter_path
            )
            if path is None:
                return False
            locator = ctx.page.locator(selector).first
            await locator.set_input_files(str(path))
            return True

        ctx.upload_fn = upload
        return ctx

    async def _await_review(
        self,
        ctx: ApplyContext,
        adapter: FlowAdapter,
        request: ApplyRequest,
        headless: bool,
        emit: Callable[[str, str], Awaitable[None]],
    ) -> FlowResult:
        """Review mode: the form is filled; wait for you to click Submit."""
        if headless:
            return FlowResult(FlowStatus.READY_FOR_REVIEW, "Filled in a headless browser.")
        await emit(
            "review",
            f"Ready for your review: check the form and click Submit "
            f"(waiting up to {request.review_timeout_seconds:.0f}s).",
        )
        deadline = time.monotonic() + request.review_timeout_seconds
        while time.monotonic() < deadline:
            try:
                if await adapter.detect_success(ctx.page):
                    return FlowResult(FlowStatus.SUBMITTED, "Submitted by you during review.")
            except Exception:
                break  # you closed the page
            await asyncio.sleep(self._review_poll_seconds)
        return FlowResult(
            FlowStatus.READY_FOR_REVIEW,
            "Review ended without a confirmed submission. "
            "If you did submit, nothing else is needed.",
            unanswered=list(ctx.unanswered),
        )

    async def _finish(
        self,
        request: ApplyRequest,
        route: Route,
        status: SubmissionStatus,
        message: str,
        emit: Callable[..., Awaitable[None]],
        *,
        unanswered: list[ScreeningQuestion] | None = None,
        answered: list[ScreeningAnswer] | None = None,
        screenshot: str | None = None,
        handovers: list[str] | None = None,
        application_url: str | None = None,
    ) -> ApplyOutcome:
        unanswered = list(unanswered or [])
        if status in _PENDING:
            self.pending.put(
                request.job_id,
                request.job,
                status.value,
                reason=message,
                board=route.safety_board,
                url=route.url,
                questions=unanswered if status is SubmissionStatus.NEEDS_ANSWERS else [],
            )
        else:
            self.pending.remove(request.job_id)
        await emit("result", message or status.value, status=status.value, screenshot=screenshot)
        return ApplyOutcome(
            status=status,
            message=message,
            portal=route.portal,
            board=route.safety_board,
            application_url=application_url or route.url,
            answered=list(answered or []),
            unanswered=unanswered,
            screenshot_path=screenshot,
            handovers=list(handovers or []),
        )

    def _emitter(self, job_id: str, board: str | None) -> Callable[..., Awaitable[None]]:
        async def emit(
            step: str, message: str, *, status: str | None = None, screenshot: str | None = None
        ) -> None:
            await self.activity.emit(
                job_id, step, message, board=board, status=status, screenshot_path=screenshot
            )

        return emit

    async def _screenshot(self, page: Page, job_id: str, status: SubmissionStatus) -> str | None:
        try:
            self._screenshot_dir.mkdir(parents=True, exist_ok=True)
            path = self._screenshot_dir / (
                f"{job_id[:16]}_{status.value}_{datetime.now(UTC):%Y%m%d%H%M%S}.png"
            )
            await page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception as exc:
            logger.debug("Screenshot failed: {}", exc)
            return None


def _application_url(route: Route) -> str:
    url = route.url.rstrip("/")
    if route.portal is PortalType.LEVER and "/apply" not in url:
        return f"{url}/apply"
    if route.portal is PortalType.ASHBY and not url.endswith("/application"):
        return f"{url}/application"
    return route.url
