"""Multi-step apply flows: the extension point for job boards and generic sites.

The original `PortalAdapter` contract (`portal.py`) assumes one form and one
Submit click. Job boards don't work like that: LinkedIn Easy Apply is a
multi-step modal, Naukri asks questions in a chatbot, Workday needs an
account and several pages. A `FlowAdapter` is still a `PortalAdapter`
(registered in the same registry, usable by the old code paths), plus a
`run(ctx)` coroutine that drives the whole flow and returns a `FlowResult`.

Every flow adapter keeps its selectors in ONE dict, `SELECTORS`, at the top
of its module, so a changed site is fixed in one place. Selectors are
best-effort; nothing here has been verified against the live sites.

Flows never decide policy themselves. Through `ApplyContext` they get:
`ctx.submit` (click the final Submit, or stop for your review),
`ctx.pause()` (randomized human-like delay), `ctx.check_blocked()` (raise on
captcha / rate-limit pages), `ctx.require_login()` (raise when the session
is gone), `ctx.fill_form()` (label-matching fill with answer memory),
`ctx.emit()` (live activity log) and `ctx.upload()` (resume/cover letter).
"""

import asyncio
import contextlib
import time
from abc import abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import ClassVar

from loguru import logger
from playwright.async_api import Page

from app.browser_automation.answers import ScreeningAnswer, ScreeningQuestion
from app.browser_automation.exceptions import BoardBlockedError, SessionExpiredError
from app.browser_automation.models import FormFieldType, FormFillOptions
from app.browser_automation.portal import PortalAdapter
from app.browser_automation.safety import detect_block
from app.browser_automation.smart_filler import FillReport, SmartFormFiller
from app.career_profile.models import CareerProfile
from app.job_discovery.models import DiscoveredJob

WAIT_SCALE = 1.0
"""Multiplier for every wait in flows (tests set it to 0)."""
_POLL_SECONDS = 0.3


class FlowStatus(StrEnum):
    SUBMITTED = "submitted"  # confirmation seen
    READY_FOR_REVIEW = "ready_for_review"  # filled, stopped before the final Submit
    NEEDS_ANSWERS = "needs_answers"
    NEEDS_RECONNECT = "needs_reconnect"
    BLOCKED = "blocked"
    HANDOVER = "handover"  # continue at `handover_url` (external company site)
    UNCONFIRMED = "unconfirmed"  # Submit clicked, no confirmation seen
    ALREADY_APPLIED = "already_applied"
    FAILED = "failed"


@dataclass
class FlowResult:
    status: FlowStatus
    message: str = ""
    handover_url: str | None = None
    unanswered: list[ScreeningQuestion] = field(default_factory=list)


@dataclass
class ApplyContext:
    page: Page
    job_id: str
    job: DiscoveredJob
    url: str
    profile: CareerProfile
    options: FormFillOptions
    filler: SmartFormFiller
    submit: bool
    """True: click the final Submit. False: stop there so you can review."""
    resume_path: Path | None = None
    cover_letter_path: Path | None = None
    pause_fn: Callable[[], Awaitable[float]] | None = None
    emit_fn: Callable[[str, str], Awaitable[None]] | None = None
    upload_fn: Callable[[str, FormFieldType], Awaitable[bool]] | None = None
    accounts_path: Path | None = None
    """Workday: where generated per-tenant account credentials are kept."""
    account_email: str | None = None
    answered: list[ScreeningAnswer] = field(default_factory=list)
    unanswered: list[ScreeningQuestion] = field(default_factory=list)
    uploaded: set[FormFieldType] = field(default_factory=set)
    max_steps: int = 12

    async def pause(self) -> None:
        if self.pause_fn is not None:
            await self.pause_fn()

    async def emit(self, step: str, message: str) -> None:
        if self.emit_fn is not None:
            await self.emit_fn(step, message)

    async def check_blocked(self) -> None:
        reason = await detect_block(self.page)
        if reason:
            raise BoardBlockedError(reason)

    async def require_login(self, adapter: "FlowAdapter") -> None:
        if adapter.requires_login and not await adapter.is_logged_in(self.page):
            raise SessionExpiredError(f"Not logged in to {adapter.portal_type.value}.")

    async def upload(self, selector: str, kind: FormFieldType) -> bool:
        if kind in self.uploaded:
            return True  # once per application, even if the input stays on screen
        if self.upload_fn is None:
            return False
        ok = await self.upload_fn(selector, kind)
        if ok:
            self.uploaded.add(kind)
            await self.emit("upload", f"Uploaded {kind.value.replace('_upload', '')}")
        return ok

    async def fill_form(self, scope: str | None = None) -> FillReport:
        upload = self.upload if self.upload_fn is not None else None
        report = await self.filler.fill(self.page, scope=scope, upload=upload)
        self.answered.extend(report.answered)
        known = {q.key for q in self.unanswered}
        self.unanswered.extend(q for q in report.unanswered if q.key not in known)
        for answer in report.answered:
            await self.emit("answer", f"{answer.question!r} <- {answer.answer!r} ({answer.source})")
        return report


class FlowAdapter(PortalAdapter):
    """A `PortalAdapter` that drives a whole multi-step apply flow itself."""

    SELECTORS: ClassVar[dict[str, str]] = {}
    requires_login: ClassVar[bool] = False

    @abstractmethod
    async def run(self, ctx: ApplyContext) -> FlowResult: ...

    # --- PortalAdapter contract, from SELECTORS ---------------------------
    @property
    def field_selectors(self) -> dict[FormFieldType, str]:
        selector = self.SELECTORS.get("resume_upload")
        return {FormFieldType.RESUME_UPLOAD: selector} if selector else {}

    async def is_logged_in(self, page: Page) -> bool:
        selector = self.SELECTORS.get("logged_in")
        return bool(selector) and await self.present(page, selector)

    async def find_apply_button(self, page: Page) -> str | None:
        selector = self.SELECTORS.get("apply_button")
        if selector and await self.present(page, selector):
            return selector
        return None

    async def submit(self, page: Page) -> None:
        await page.click(self.SELECTORS["submit"])

    async def detect_success(self, page: Page) -> bool:
        selector = self.SELECTORS.get("success")
        return bool(selector) and await self.present(page, selector)

    # --- helpers -----------------------------------------------------------
    @staticmethod
    async def present(page: Page, selector: str) -> bool:
        try:
            return await page.locator(selector).count() > 0
        except Exception:
            return False

    async def click(self, ctx: ApplyContext, selector: str, step: str | None = None) -> None:
        await ctx.pause()
        if step:
            await ctx.emit(step, f"Clicking {step.replace('_', ' ')}")
        await ctx.page.locator(selector).first.click()

    async def wait_for_any(
        self, page: Page, selectors: list[str], timeout_ms: float = 8000
    ) -> str | None:
        """Wait until one of `selectors` appears; returns it (or `None` on timeout).

        Polls each selector separately: `text=` selectors can't be joined
        into one comma list.
        """
        deadline = time.monotonic() + timeout_ms / 1000 * WAIT_SCALE
        while True:
            for selector in selectors:
                if selector and await self.present(page, selector):
                    return selector
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(_POLL_SECONDS)

    async def confirm(self, ctx: ApplyContext, timeout_ms: float = 15000) -> FlowResult:
        """After clicking Submit: `SUBMITTED` only if a confirmation shows up."""
        if await self.wait_for_any(ctx.page, [self.SELECTORS.get("success", "")], timeout_ms):
            await ctx.emit("confirmed", "Confirmation seen")
            return FlowResult(FlowStatus.SUBMITTED, "Confirmation seen.")
        await ctx.check_blocked()
        return FlowResult(
            FlowStatus.UNCONFIRMED,
            "Submit was clicked but no confirmation appeared; check this one by hand.",
        )

    async def external_link(self, ctx: ApplyContext, selector: str) -> str | None:
        """The URL an "Apply on company site" control leads to, without staying there."""
        page = ctx.page
        external = ctx.job.metadata.get("apply_url")
        locator = page.locator(selector).first
        try:
            href = await locator.get_attribute("href")
        except Exception:
            href = None
        if href and href.startswith("http"):
            return href
        if isinstance(external, str) and external.startswith("http"):
            return external
        try:
            await ctx.pause()
            async with page.expect_popup(timeout=10000) as popup_info:
                await locator.click()
            popup = await popup_info.value
            with contextlib.suppress(Exception):
                await popup.wait_for_load_state("domcontentloaded", timeout=15000)
            url = popup.url
            await popup.close()
            return url if url.startswith("http") else None
        except Exception as exc:
            logger.debug("No popup for external apply: {}", exc)
        return None

    def unanswered_result(self, ctx: ApplyContext, where: str) -> FlowResult:
        labels = ", ".join(q.label for q in ctx.unanswered[:5])
        return FlowResult(
            FlowStatus.NEEDS_ANSWERS,
            f"Required questions without an answer on {where}: {labels}",
            unanswered=list(ctx.unanswered),
        )

    async def finish_step(self, ctx: ApplyContext, where: str) -> FlowResult:
        """At the final Submit control: submit, or stop for review."""
        if ctx.unanswered:
            if ctx.submit:
                return self.unanswered_result(ctx, where)
            return FlowResult(
                FlowStatus.READY_FOR_REVIEW,
                f"Filled; answer {len(ctx.unanswered)} remaining question(s) and click Submit.",
                unanswered=list(ctx.unanswered),
            )
        if not ctx.submit:
            return FlowResult(FlowStatus.READY_FOR_REVIEW, "Filled; review and click Submit.")
        await self.click(ctx, self.SELECTORS["submit"], "submit")
        return await self.confirm(ctx)
