"""Naukri: one-click "Apply", sometimes followed by a chatbot questionnaire.

On Naukri the Apply button *is* the submission, so in review mode the flow
stops before clicking it: you click Apply (and answer the chatbot) yourself,
and the dispatcher watches for the confirmation. In submit mode the chatbot
questions are answered from the answer chain; an unknown question stops the
job as `needs_answers`.

"Apply on company site" jobs are handed over to the company-site adapters.
Requires `python -m app.autopilot connect naukri`. Naukri's terms prohibit
automation; the default board mode is `review`.
"""

from typing import ClassVar

from app.browser_automation.answers import ScreeningQuestion
from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.models import PortalType
from app.browser_automation.portal import register_portal

# --- Selectors: best-effort; fix here -------------------------------------------
SELECTORS: dict[str, str] = {
    "logged_in": ".nI-gNb-drawer__icon, .nI-gNb-info, a[href*='mnjuser/profile']",
    "apply_button": "button#apply-button, button.apply-button:not(:has-text('company site'))",
    "company_site": "button#company-site-button, button:has-text('Apply on company site')",
    "already_applied": (
        "#already-applied, button:has-text('Applied'), span:has-text('Already Applied')"
    ),
    "chatbot": ".chatbot_DrawerContentWrapper, [class*='chatbot_Drawer']",
    "chat_question": ".chatbot_ListItem .botMsg, [class*='botItem'] span",
    "chat_input": (
        "div.textArea[contenteditable='true'], "
        "[class*='chatbot_InputContainer'] [contenteditable='true']"
    ),
    "chat_option": (
        ".ssrc__radio-btn-container label, [class*='singleselect-radiobutton'] label, .chatbot_Chip"
    ),
    "chat_save": ".sendMsg, [class*='sendMsgbtn'], button:has-text('Save')",
    "success": (
        ":text-matches('successfully applied|applied successfully"
        "|application (sent|submitted)', 'i'), "
        "span.apply-message"
    ),
}

# Reads the chatbot's latest question and its choices in one round trip.
_CHAT_STATE_JS = """(sel) => {
  const qs = document.querySelectorAll(sel.question);
  const last = qs.length ? qs[qs.length - 1].innerText.trim() : '';
  const opts = [...document.querySelectorAll(sel.option)]
    .map(o => o.innerText.trim()).filter(Boolean);
  return {question: last, options: opts, count: qs.length};
}"""
_CLICK_OPTION_JS = """([sel, index]) => {
  const opts = document.querySelectorAll(sel);
  if (opts[index]) { opts[index].click(); return true; }
  return false;
}"""

_MAX_CHAT_QUESTIONS = 15


@register_portal(PortalType.NAUKRI)
class NaukriAdapter(FlowAdapter):
    SELECTORS: ClassVar[dict[str, str]] = SELECTORS
    requires_login: ClassVar[bool] = True

    @property
    def portal_type(self) -> PortalType:
        return PortalType.NAUKRI

    async def submit(self, page) -> None:  # noqa: ANN001
        await page.click(SELECTORS["apply_button"])

    async def run(self, ctx: ApplyContext) -> FlowResult:
        page = ctx.page
        await ctx.emit("open", f"Opening {ctx.url}")
        await page.goto(ctx.url, wait_until="domcontentloaded")
        await ctx.pause()
        await ctx.check_blocked()
        await ctx.require_login(self)

        if await self.present(page, SELECTORS["already_applied"]):
            return FlowResult(FlowStatus.ALREADY_APPLIED, "Naukri shows this job as applied.")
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
            # The Apply click *is* the submission on Naukri: leave it to you.
            return FlowResult(
                FlowStatus.READY_FOR_REVIEW, "Review the job, then click Apply yourself."
            )

        await self.click(ctx, SELECTORS["apply_button"], "apply")
        chat = await self.wait_for_any(page, [SELECTORS["success"], SELECTORS["chatbot"]], 10000)
        if chat == SELECTORS["success"]:
            return FlowResult(FlowStatus.SUBMITTED, "Naukri confirmed the application.")
        if chat == SELECTORS["chatbot"]:
            result = await self._chatbot(ctx)
            if result is not None:
                return result
        return await self.confirm(ctx)

    async def _chatbot(self, ctx: ApplyContext) -> FlowResult | None:
        page = ctx.page
        last_count = -1
        for _ in range(_MAX_CHAT_QUESTIONS):
            await ctx.check_blocked()
            if await self.present(page, SELECTORS["success"]):
                return None
            if not await self.present(page, SELECTORS["chatbot"]):
                return None
            state = await page.evaluate(
                _CHAT_STATE_JS,
                {"question": SELECTORS["chat_question"], "option": SELECTORS["chat_option"]},
            )
            text, options = state.get("question") or "", state.get("options") or []
            if not text or state.get("count") == last_count:
                return None  # nothing new asked
            last_count = state.get("count")
            question = ScreeningQuestion(
                label=text,
                input_type="radio" if options else "text",
                options=options,
                required=True,
            )
            answer = await ctx.filler.answerer.answer(question)
            if answer is None:
                ctx.unanswered.append(question)
                return self.unanswered_result(ctx, "the Naukri questionnaire")
            ctx.answered.append(answer)
            await ctx.emit("answer", f"{text!r} <- {answer.answer!r} ({answer.source})")
            await ctx.pause()
            if options:
                index = options.index(answer.answer) if answer.answer in options else -1
                if index < 0:
                    ctx.unanswered.append(question)
                    return self.unanswered_result(ctx, "the Naukri questionnaire")
                await page.evaluate(_CLICK_OPTION_JS, [SELECTORS["chat_option"], index])
            else:
                await page.locator(SELECTORS["chat_input"]).first.fill(answer.answer)
            if await self.present(page, SELECTORS["chat_save"]):
                await page.locator(SELECTORS["chat_save"]).first.click()
            await ctx.pause()
        return None
