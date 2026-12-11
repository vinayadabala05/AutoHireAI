"""LinkedIn Easy Apply: a multi-step modal (contact, resume, screening
questions, review, submit). Requires a connected session
(`python -m app.autopilot connect linkedin`).

Jobs without Easy Apply are handed over: the external "Apply" link is
followed and the company site adapter (Workday / Greenhouse / Lever /
Ashby / generic) takes over.

LinkedIn's terms prohibit automation; the default board mode is `review`.
"""

from typing import ClassVar

from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.models import FormFieldType, PortalType
from app.browser_automation.portal import register_portal

# --- Selectors: best-effort; fix here -------------------------------------------
SELECTORS: dict[str, str] = {
    "logged_in": "img.global-nav__me-photo, .global-nav__me",
    "apply_button": (
        "button.jobs-apply-button:has-text('Easy Apply'), button[aria-label*='Easy Apply']"
    ),
    "external_apply": (
        "button.jobs-apply-button:not(:has-text('Easy Apply')), a.jobs-apply-button, "
        "a[aria-label*='Apply on company website']"
    ),
    "already_applied": (
        ".jobs-s-apply__application-link, .artdeco-inline-feedback--success:has-text('Applied')"
    ),
    "modal": ".jobs-easy-apply-modal, div[data-test-modal][role='dialog']",
    "next": "button[aria-label='Continue to next step']",
    "review": "button[aria-label='Review your application']",
    "submit": "button[aria-label='Submit application']",
    "resume_upload": ".jobs-easy-apply-modal input[type='file']",
    "follow_company": "input#follow-company-checkbox:checked",
    "follow_company_label": "label[for='follow-company-checkbox']",
    "errors": ".artdeco-inline-feedback--error, [data-test-form-element-error-messages]",
    "success": (
        "h3:has-text('Your application was sent'), h2:has-text('Application sent'), "
        ":text-matches('your application was sent', 'i')"
    ),
}


@register_portal(PortalType.LINKEDIN)
class LinkedInEasyApplyAdapter(FlowAdapter):
    SELECTORS: ClassVar[dict[str, str]] = SELECTORS
    requires_login: ClassVar[bool] = True

    # Kept for the original single-form contract and its tests.
    _APPLY_BUTTON_SELECTOR = SELECTORS["apply_button"]
    _SUBMIT_SELECTOR = SELECTORS["submit"]
    _NEXT_STEP_SELECTOR = SELECTORS["next"]
    _SUCCESS_SELECTOR = SELECTORS["success"]
    _LOGGED_IN_SELECTOR = SELECTORS["logged_in"]

    @property
    def portal_type(self) -> PortalType:
        return PortalType.LINKEDIN

    @property
    def field_selectors(self) -> dict[FormFieldType, str]:
        return {
            FormFieldType.PHONE: "input[id*='phoneNumber']",
            FormFieldType.RESUME_UPLOAD: SELECTORS["resume_upload"],
        }

    async def submit(self, page) -> None:  # noqa: ANN001
        if await self.present(page, SELECTORS["next"]):
            await page.click(SELECTORS["next"])
        await page.click(SELECTORS["submit"])

    async def run(self, ctx: ApplyContext) -> FlowResult:
        page = ctx.page
        await ctx.emit("open", f"Opening {ctx.url}")
        await page.goto(ctx.url, wait_until="domcontentloaded")
        await ctx.pause()
        await ctx.check_blocked()
        await ctx.require_login(self)

        if await self.present(page, SELECTORS["already_applied"]):
            return FlowResult(FlowStatus.ALREADY_APPLIED, "LinkedIn shows this job as applied.")

        easy = await self.wait_for_any(
            page, [SELECTORS["apply_button"], SELECTORS["external_apply"]], 8000
        )
        if easy != SELECTORS["apply_button"]:
            if easy is None:
                return FlowResult(FlowStatus.FAILED, "No Easy Apply or Apply button found.")
            url = await self.external_link(ctx, SELECTORS["external_apply"])
            if not url:
                return FlowResult(FlowStatus.FAILED, "Could not find the external apply URL.")
            await ctx.emit("handover", f"Not Easy Apply; continuing on {url}")
            return FlowResult(FlowStatus.HANDOVER, "External application.", handover_url=url)

        await self.click(ctx, SELECTORS["apply_button"], "easy_apply")
        if await self.wait_for_any(page, [SELECTORS["modal"]], 10000) is None:
            await ctx.check_blocked()
            return FlowResult(FlowStatus.FAILED, "The Easy Apply dialog did not open.")

        for step in range(ctx.max_steps):
            await ctx.check_blocked()
            await ctx.fill_form(scope=SELECTORS["modal"])
            if await self.present(page, SELECTORS["submit"]):
                if await self.present(page, SELECTORS["follow_company"]):
                    await page.locator(SELECTORS["follow_company_label"]).first.click()
                return await self.finish_step(ctx, "LinkedIn Easy Apply")
            if ctx.unanswered:
                if ctx.submit:
                    return self.unanswered_result(ctx, "LinkedIn Easy Apply")
                return FlowResult(
                    FlowStatus.READY_FOR_REVIEW,
                    "Filled what is known; answer the remaining questions and submit.",
                    unanswered=list(ctx.unanswered),
                )
            button = SELECTORS["review"] if await self.present(page, SELECTORS["review"]) else None
            if button is None and await self.present(page, SELECTORS["next"]):
                button = SELECTORS["next"]
            if button is None:
                return FlowResult(FlowStatus.FAILED, f"Easy Apply step {step + 1}: no Next button.")
            await self.click(ctx, button, "next_step")
            if await self.present(page, SELECTORS["errors"]):
                return FlowResult(
                    FlowStatus.NEEDS_ANSWERS if ctx.submit else FlowStatus.READY_FOR_REVIEW,
                    "LinkedIn rejected a step (a required answer is missing or invalid).",
                    unanswered=list(ctx.unanswered),
                )
        return FlowResult(FlowStatus.FAILED, "Easy Apply had more steps than expected.")
