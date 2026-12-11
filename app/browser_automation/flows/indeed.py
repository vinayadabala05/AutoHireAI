"""Indeed: the "Indeed Apply" multi-step flow (often in a new tab on
smartapply.indeed.com). "Apply on company site" jobs are handed over.

Requires `python -m app.autopilot connect indeed`. Indeed's terms prohibit
automation; the default board mode is `review`.
"""

from typing import ClassVar

from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.models import PortalType
from app.browser_automation.portal import register_portal

# --- Selectors: best-effort; fix here -------------------------------------------
SELECTORS: dict[str, str] = {
    "logged_in": (
        "[data-gnav-element-name='AccountMenu'], #AccountMenu, a[href*='myjobs.indeed.com']"
    ),
    "apply_button": (
        "#indeedApplyButton, button[id*='indeedApplyButton'], "
        "button.jobsearch-IndeedApplyButton-newDesign"
    ),
    "external_apply": (
        "#applyButtonLinkContainer a, button[aria-label*='Apply on company site'], "
        "a:has-text('Apply on company site')"
    ),
    "already_applied": ":text-matches('you applied|applied on', 'i'):visible",
    "continue": "button:has-text('Continue'), button[data-testid*='continue-button']",
    "review": "button:has-text('Review your application')",
    "submit": (
        "button:has-text('Submit your application'), button[data-testid*='submit-application']"
    ),
    "resume_upload": "input[type='file']",
    "errors": "[role='alert']:visible, .ia-error:visible",
    "success": (
        ":text-matches('your application has been submitted|application submitted', 'i'), "
        "h1:has-text('submitted')"
    ),
}


@register_portal(PortalType.INDEED)
class IndeedAdapter(FlowAdapter):
    SELECTORS: ClassVar[dict[str, str]] = SELECTORS
    requires_login: ClassVar[bool] = True

    @property
    def portal_type(self) -> PortalType:
        return PortalType.INDEED

    async def run(self, ctx: ApplyContext) -> FlowResult:
        await ctx.emit("open", f"Opening {ctx.url}")
        await ctx.page.goto(ctx.url, wait_until="domcontentloaded")
        await ctx.pause()
        await ctx.check_blocked()
        await ctx.require_login(self)

        if await self.present(ctx.page, SELECTORS["already_applied"]):
            return FlowResult(FlowStatus.ALREADY_APPLIED, "Indeed shows this job as applied.")
        found = await self.wait_for_any(
            ctx.page, [SELECTORS["apply_button"], SELECTORS["external_apply"]], 8000
        )
        if found == SELECTORS["external_apply"]:
            url = await self.external_link(ctx, SELECTORS["external_apply"])
            if not url:
                return FlowResult(FlowStatus.FAILED, "Could not find the company-site URL.")
            await ctx.emit("handover", f"Company-site job; continuing on {url}")
            return FlowResult(FlowStatus.HANDOVER, "External application.", handover_url=url)
        if found is None:
            return FlowResult(FlowStatus.FAILED, "No Indeed Apply button found.")

        await ctx.pause()
        await ctx.emit("apply", "Opening Indeed Apply")
        try:
            async with ctx.page.expect_popup(timeout=8000) as popup_info:
                await ctx.page.locator(SELECTORS["apply_button"]).first.click()
            ctx.page = await popup_info.value  # Indeed Apply opened in a new tab
            await ctx.page.wait_for_load_state("domcontentloaded")
        except Exception:
            pass  # same tab

        for step in range(ctx.max_steps):
            await ctx.pause()
            await ctx.check_blocked()
            await ctx.fill_form()
            if await self.present(ctx.page, SELECTORS["submit"]):
                return await self.finish_step(ctx, "Indeed Apply")
            if ctx.unanswered:
                if ctx.submit:
                    return self.unanswered_result(ctx, "Indeed Apply")
                return FlowResult(
                    FlowStatus.READY_FOR_REVIEW,
                    "Filled what is known; answer the remaining questions and submit.",
                    unanswered=list(ctx.unanswered),
                )
            button = None
            for key in ("review", "continue"):
                if await self.present(ctx.page, SELECTORS[key]):
                    button = SELECTORS[key]
                    break
            if button is None:
                return FlowResult(FlowStatus.FAILED, f"Indeed Apply step {step + 1}: no Continue.")
            await self.click(ctx, button, "continue")
            if await self.present(ctx.page, SELECTORS["errors"]):
                return FlowResult(
                    FlowStatus.NEEDS_ANSWERS if ctx.submit else FlowStatus.READY_FOR_REVIEW,
                    "Indeed rejected a step (a required answer is missing or invalid).",
                    unanswered=list(ctx.unanswered),
                )
        return FlowResult(FlowStatus.FAILED, "Indeed Apply had more steps than expected.")
