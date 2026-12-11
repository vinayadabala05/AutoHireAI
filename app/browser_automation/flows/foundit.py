"""Foundit (formerly Monster India): "Apply" button, sometimes followed by
a questionnaire dialog. "Apply on company website" jobs are handed over.

Like Naukri, the Apply click is the submission, so review mode stops
before it. Requires `python -m app.autopilot connect foundit`. Foundit's
terms prohibit automation; the default board mode is `review`.
"""

from typing import ClassVar

from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.models import PortalType
from app.browser_automation.portal import register_portal

# --- Selectors: best-effort; fix here -------------------------------------------
SELECTORS: dict[str, str] = {
    "logged_in": ".userName, [class*='profileName'], a[href*='/seeker/profile'], .user-profile",
    "apply_button": (
        "#applyBtn, button.applyBtn, button:has-text('Apply Now'), button:text-is('Apply')"
    ),
    "company_site": (
        "button:has-text('Apply on company website'), a:has-text('Apply on company website')"
    ),
    "already_applied": "button:has-text('Applied'), :text-matches('already applied', 'i')",
    "questionnaire": (
        ".questionnaire, [class*='Questionnaire'], [class*='questionnaire'], div[role='dialog']"
    ),
    "submit": (
        "div[role='dialog'] button:has-text('Submit'), "
        "[class*='uestionnaire'] button:has-text('Submit')"
    ),
    "success": (
        "text=/applied successfully|successfully applied|application (has been )?submitted/i"
    ),
}


@register_portal(PortalType.FOUNDIT)
class FounditAdapter(FlowAdapter):
    SELECTORS: ClassVar[dict[str, str]] = SELECTORS
    requires_login: ClassVar[bool] = True

    @property
    def portal_type(self) -> PortalType:
        return PortalType.FOUNDIT

    async def run(self, ctx: ApplyContext) -> FlowResult:
        page = ctx.page
        await ctx.emit("open", f"Opening {ctx.url}")
        await page.goto(ctx.url, wait_until="domcontentloaded")
        await ctx.pause()
        await ctx.check_blocked()
        await ctx.require_login(self)

        if await self.present(page, SELECTORS["already_applied"]):
            return FlowResult(FlowStatus.ALREADY_APPLIED, "Foundit shows this job as applied.")
        found = await self.wait_for_any(
            page, [SELECTORS["apply_button"], SELECTORS["company_site"]], 8000
        )
        if found == SELECTORS["company_site"]:
            url = await self.external_link(ctx, SELECTORS["company_site"])
            if not url:
                return FlowResult(FlowStatus.FAILED, "Could not find the company-site URL.")
            await ctx.emit("handover", f"Company-site job; continuing on {url}")
            return FlowResult(FlowStatus.HANDOVER, "External application.", handover_url=url)
        if found is None:
            return FlowResult(FlowStatus.FAILED, "No Apply button found.")
        if not ctx.submit:
            return FlowResult(
                FlowStatus.READY_FOR_REVIEW, "Review the job, then click Apply yourself."
            )

        await self.click(ctx, SELECTORS["apply_button"], "apply")
        shown = await self.wait_for_any(
            page, [SELECTORS["success"], SELECTORS["questionnaire"]], 10000
        )
        if shown == SELECTORS["questionnaire"]:
            scope = None
            for candidate in SELECTORS["questionnaire"].split(","):
                if await self.present(page, candidate.strip()):
                    scope = candidate.strip()
                    break
            await ctx.fill_form(scope=scope)
            return await self.finish_step(ctx, "the Foundit questionnaire")
        return await self.confirm(ctx)
