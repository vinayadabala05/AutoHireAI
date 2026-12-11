"""Generic company career site: find the form, fill it by label matching, submit.

Works on any site that renders a normal HTML form (not inside an iframe):
fields are recognized by label / name / placeholder / aria-label (see
`field_matching.py`), file inputs get the resume / cover letter, and any
other question goes through the answer chain (profile -> form answers ->
memory -> AI for low-risk free text -> ask you).

Sites that require creating an account (a password field on the form) are
not handled here; they are reported as failed with a clear reason.

`ClassicFlowAdapter` wraps the Greenhouse/Lever/Ashby adapters so a job
board handing over to one of them gets the precise per-portal selectors
first, then label matching for the employer's custom questions.
"""

from typing import ClassVar

from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.form_filler import FormFiller
from app.browser_automation.models import FormFieldType, PortalType
from app.browser_automation.portal import PortalAdapter, register_portal
from app.browser_automation.smart_filler import scan_questions

# --- Selectors: best-effort; fix here -------------------------------------------
SELECTORS: dict[str, str] = {
    "apply_button": (
        "a:has-text('Apply now'), button:has-text('Apply now'), "
        "a:has-text('Apply for this job'), button:has-text('Apply for this job'), "
        "a:has-text('Apply for this position'), button:has-text('Apply for this position'), "
        "a[href*='apply']:has-text('Apply'), button:has-text('Apply')"
    ),
    "submit": (
        "button[type='submit']:has-text('Submit'), button:has-text('Submit application'), "
        "button:has-text('Submit Application'), button:has-text('Send application'), "
        "input[type='submit'], button[type='submit']"
    ),
    "next": (
        "button:has-text('Next'), button:has-text('Continue'), "
        "button:has-text('Save and continue'), button:has-text('Save & Continue')"
    ),
    "success": (
        "text=/thank(s| you) for (applying|your application|your interest|submitting)"
        "|application (has been |was )?(submitted|received|sent)"
        "|we('ve| have) received your application/i"
    ),
    "password": "input[type='password']",
    "form_field": "form input:not([type='hidden']), form textarea, form select, input[type='file']",
}

_MAX_PAGES = 6


@register_portal(PortalType.GENERIC)
class GenericCompanySiteAdapter(FlowAdapter):
    SELECTORS: ClassVar[dict[str, str]] = SELECTORS

    @property
    def portal_type(self) -> PortalType:
        return PortalType.GENERIC

    async def run(self, ctx: ApplyContext) -> FlowResult:
        page = ctx.page
        await ctx.emit("open", f"Opening {ctx.url}")
        await page.goto(ctx.url, wait_until="domcontentloaded")
        await ctx.pause()
        await ctx.check_blocked()
        await self.before_fill(ctx)

        found = await scan_questions(page)
        if not any(q.input_type == "file" for q in found):
            # A job description page: open the form first instead of filling
            # whatever newsletter / search box happens to be there.
            apply = await self.find_apply_button(page)
            if apply is not None:
                await self._open_apply(ctx, apply)
                await ctx.check_blocked()
        report = await ctx.fill_form()
        if not _real_form(report.questions):
            return FlowResult(
                FlowStatus.FAILED,
                "No application form found (it may be inside an iframe or need an account).",
            )
        if await self.present(page, self.SELECTORS["password"]) and not report.answered:
            return FlowResult(
                FlowStatus.FAILED, "This site needs an account to apply; apply manually."
            )

        for _ in range(_MAX_PAGES):
            await ctx.emit("filled", f"Filled {len(report.answered)} field(s) on this page")
            if await self.present(page, self.SELECTORS["submit"]) and not await self._has_next(
                page
            ):
                return await self.finish_step(ctx, "the application form")
            if await self._has_next(page):
                if ctx.unanswered and ctx.submit:
                    return self.unanswered_result(ctx, "the application form")
                await self.click(ctx, self.SELECTORS["next"], "next")
                await ctx.check_blocked()
                report = await ctx.fill_form()
                continue
            break
        if not ctx.submit:
            return FlowResult(FlowStatus.READY_FOR_REVIEW, "Filled; find and click Submit.")
        return FlowResult(FlowStatus.FAILED, "Could not find the Submit button.")

    async def before_fill(self, ctx: ApplyContext) -> None:
        """Hook for subclasses (e.g. classic portals fill known selectors first)."""

    async def _has_next(self, page: Page) -> bool:
        return await self.present(page, self.SELECTORS.get("next", ""))

    async def _open_apply(self, ctx: ApplyContext, selector: str) -> None:
        await ctx.pause()
        await ctx.emit("apply", "Opening the application form")
        try:
            async with ctx.page.expect_navigation(timeout=15000):
                await ctx.page.locator(selector).first.click()
        except PlaywrightTimeoutError:
            pass  # in-page form or modal
        await ctx.pause()


def _real_form(questions: list) -> bool:
    """More than a lone search box: at least one file input or two fields."""
    return any(q.input_type == "file" for q in questions) or len(questions) >= 2


class ClassicFlowAdapter(GenericCompanySiteAdapter):
    """Greenhouse / Lever / Ashby with their own selectors, then label matching."""

    def __init__(self, inner: PortalAdapter) -> None:
        self._inner = inner
        self.SELECTORS = {  # type: ignore[misc]
            **SELECTORS,
            "apply_button": getattr(inner, "_APPLY_BUTTON_SELECTOR", SELECTORS["apply_button"]),
            "submit": getattr(inner, "_SUBMIT_SELECTOR", SELECTORS["submit"]),
            "success": getattr(inner, "_SUCCESS_SELECTOR", SELECTORS["success"]),
            "next": "",
        }

    @property
    def portal_type(self) -> PortalType:
        return self._inner.portal_type

    @property
    def field_selectors(self) -> dict[FormFieldType, str]:
        return self._inner.field_selectors

    async def before_fill(self, ctx: ApplyContext) -> None:
        apply = await self._inner.find_apply_button(ctx.page)
        if apply is not None:
            await self._open_apply(ctx, apply)
        try:
            result = await FormFiller().fill(ctx.page, self._inner, ctx.profile, ctx.options)
            if result.filled_fields:
                await ctx.emit("filled", f"Filled {len(result.filled_fields)} known field(s)")
        except Exception as exc:
            await ctx.emit("fill_warning", f"Known-field fill incomplete: {exc}")
        selectors = self._inner.field_selectors
        for kind in (FormFieldType.RESUME_UPLOAD, FormFieldType.COVER_LETTER_UPLOAD):
            selector = selectors.get(kind)
            if selector and await self.present(ctx.page, selector):
                try:
                    await ctx.upload(selector, kind)
                except Exception as exc:
                    await ctx.emit("upload_warning", f"{kind.value} upload failed: {exc}")
