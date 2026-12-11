"""Workday (`*.myworkdayjobs.com`): every company ("tenant") has its own
candidate account. The flow signs in with the account stored for the tenant,
or creates one with your email and a generated password, kept locally in
`data/sessions/workday/accounts.json`, encrypted so only your user account
on this computer can read it (`app.core.secure_store`).
Then it walks the pages - My Information, My Experience (resume upload),
Application Questions, Voluntary Disclosures, Review -
filling by `data-automation-id` and label matching.

Voluntary disclosures (gender, ethnicity, veteran, disability) are legal
questions: answered only from your saved answers, never by the LLM.
If the tenant requires email verification after sign-up, the job is
recorded as `needs_reconnect`: verify the email, then `retry`.
"""

import secrets
import string
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from app.browser_automation.board_sessions import workday_tenant
from app.browser_automation.exceptions import SessionExpiredError
from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.models import FormFieldType, PortalType
from app.browser_automation.portal import register_portal
from app.core import secure_store

# --- Selectors: best-effort; fix here -------------------------------------------
SELECTORS: dict[str, str] = {
    "logged_in": (
        "[data-automation-id='utilityButtonSignOut'], [data-automation-id='accountSettingsButton']"
    ),
    "apply_button": (
        "a[data-automation-id='adventureButton'], button[data-automation-id='adventureButton']"
    ),
    "apply_manually": (
        "a[data-automation-id='applyManually'], button[data-automation-id='applyManually']"
    ),
    "sign_in_link": "button[data-automation-id='signInLink'], a[data-automation-id='signInLink']",
    "create_account_link": (
        "button[data-automation-id='createAccountLink'], a[data-automation-id='createAccountLink']"
    ),
    "email": "input[data-automation-id='email']",
    "password": "input[data-automation-id='password']",
    "verify_password": "input[data-automation-id='verifyPassword']",
    "create_account_checkbox": "input[data-automation-id='createAccountCheckbox']",
    "create_account_submit": (
        "[data-automation-id='createAccountSubmitButton'], button:has-text('Create Account')"
    ),
    "sign_in_submit": "[data-automation-id='signInSubmitButton'], button:has-text('Sign In')",
    "verify_email_notice": "text=/verify your (email|account)|verification email/i",
    "sign_in_error": "[data-automation-id='errorMessage'], [data-automation-id='signInError']",
    "first_name": "input[data-automation-id='legalNameSection_firstName']",
    "last_name": "input[data-automation-id='legalNameSection_lastName']",
    "address_line": "input[data-automation-id='addressSection_addressLine1']",
    "city": "input[data-automation-id='addressSection_city']",
    "postal_code": "input[data-automation-id='addressSection_postalCode']",
    "phone": "input[data-automation-id='phone-number']",
    "resume_upload": "input[data-automation-id='file-upload-input-ref'], input[type='file']",
    "next": (
        "button[data-automation-id='bottom-navigation-next-button'], "
        "button[data-automation-id='pageFooterNextButton']"
    ),
    "submit": (
        "button[data-automation-id='bottom-navigation-next-button']:has-text('Submit'), "
        "button[data-automation-id='pageFooterNextButton']:has-text('Submit')"
    ),
    "page_errors": "[data-automation-id='errorMessage'], [data-automation-id='inputAlert']",
    "terms_checkbox": "input[data-automation-id='agreementCheckbox']",
    "success": (
        ":text-matches('application (was |has been )?submitted|thank(s| you) for applying', 'i'), "
        "[data-automation-id='congratulationsPopup']"
    ),
}

_MAX_PAGES = 8


class WorkdayAccounts:
    """`data/sessions/workday/accounts.json`: {tenant: {email, password, created_at}}."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def get(self, tenant: str) -> dict[str, str] | None:
        return self._load().get(tenant)

    def create(self, tenant: str, email: str) -> dict[str, str]:
        account = {
            "email": email,
            "password": generate_password(),
            "created_at": datetime.now(UTC).isoformat(),
            "verified": "unknown",
        }
        data = self._load()
        data[tenant] = account
        secure_store.write_json(self.path, data)
        return account

    def _load(self) -> dict[str, dict[str, str]]:
        if not self.path.exists():
            return {}
        try:
            return secure_store.read_json(self.path, migrate=True) or {}
        except (OSError, ValueError, secure_store.SecretStoreError):
            return {}


def generate_password(length: int = 16) -> str:
    """Meets typical Workday rules: upper, lower, digit, special, 8+ chars."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            any(c.islower() for c in password)
            and any(c.isupper() for c in password)
            and any(c.isdigit() for c in password)
            and any(c in "!@#$%^&*" for c in password)
        ):
            return password


@register_portal(PortalType.WORKDAY)
class WorkdayAdapter(FlowAdapter):
    SELECTORS: ClassVar[dict[str, str]] = SELECTORS

    @property
    def portal_type(self) -> PortalType:
        return PortalType.WORKDAY

    async def run(self, ctx: ApplyContext) -> FlowResult:
        page = ctx.page
        await ctx.emit("open", f"Opening {ctx.url}")
        await page.goto(ctx.url, wait_until="domcontentloaded")
        await ctx.pause()
        await ctx.check_blocked()

        if await self.find_apply_button(page):
            await self.click(ctx, SELECTORS["apply_button"], "apply")
            if await self.wait_for_any(page, [SELECTORS["apply_manually"]], 6000):
                await self.click(ctx, SELECTORS["apply_manually"], "apply_manually")

        auth = await self._authenticate(ctx)
        if auth is not None:
            return auth

        for page_no in range(_MAX_PAGES):
            await ctx.pause()
            await ctx.check_blocked()
            await self._fill_known(ctx)
            await ctx.fill_form()
            if await self.present(page, SELECTORS["submit"]):
                return await self.finish_step(ctx, "Workday review")
            if not await self.present(page, SELECTORS["next"]):
                return FlowResult(FlowStatus.FAILED, f"Workday page {page_no + 1}: no Next button.")
            if ctx.unanswered and ctx.submit:
                return self.unanswered_result(ctx, "Workday")
            await self.click(ctx, SELECTORS["next"], "next_page")
            if await self.present(page, SELECTORS["page_errors"]):
                if not ctx.submit:
                    return FlowResult(
                        FlowStatus.READY_FOR_REVIEW,
                        "Workday flagged a field; fix it and continue in the browser.",
                        unanswered=list(ctx.unanswered),
                    )
                return FlowResult(
                    FlowStatus.NEEDS_ANSWERS,
                    "Workday flagged a required field that has no answer.",
                    unanswered=list(ctx.unanswered),
                )
        return FlowResult(FlowStatus.FAILED, "Workday had more pages than expected.")

    async def _authenticate(self, ctx: ApplyContext) -> FlowResult | None:
        page = ctx.page
        if await self.is_logged_in(page) or not (
            await self.wait_for_any(
                page,
                [SELECTORS["email"], SELECTORS["sign_in_link"], SELECTORS["create_account_link"]],
                6000,
            )
        ):
            return None  # already signed in, or this tenant allows guest apply
        tenant = workday_tenant(ctx.url)
        accounts = WorkdayAccounts(ctx.accounts_path or Path("data/sessions/workday/accounts.json"))
        account = accounts.get(tenant)
        email = ctx.account_email or ctx.profile.personal_info.email

        if account is None:
            if await self.present(
                page, SELECTORS["create_account_link"]
            ) and not await self.present(page, SELECTORS["verify_password"]):
                await self.click(ctx, SELECTORS["create_account_link"], "create_account")
            account = accounts.create(tenant, email)  # saved before submitting the form
            await ctx.emit("account", f"Creating a Workday account for {tenant} ({email})")
            await page.locator(SELECTORS["email"]).first.fill(account["email"])
            await page.locator(SELECTORS["password"]).first.fill(account["password"])
            if await self.present(page, SELECTORS["verify_password"]):
                await page.locator(SELECTORS["verify_password"]).first.fill(account["password"])
            if await self.present(page, SELECTORS["create_account_checkbox"]):
                await page.locator(SELECTORS["create_account_checkbox"]).first.check()
            await self.click(ctx, SELECTORS["create_account_submit"], "create_account_submit")
        else:
            if await self.present(page, SELECTORS["sign_in_link"]) and not await self.present(
                page, SELECTORS["password"]
            ):
                await self.click(ctx, SELECTORS["sign_in_link"], "sign_in")
            await ctx.emit("account", f"Signing in to Workday for {tenant}")
            await page.locator(SELECTORS["email"]).first.fill(account["email"])
            await page.locator(SELECTORS["password"]).first.fill(account["password"])
            await self.click(ctx, SELECTORS["sign_in_submit"], "sign_in_submit")

        await ctx.pause()
        await ctx.check_blocked()
        if await self.present(page, SELECTORS["verify_email_notice"]):
            raise SessionExpiredError(
                f"Workday ({tenant}) sent a verification email to {email}; verify it, then retry."
            )
        if await self.present(page, SELECTORS["sign_in_error"]) and await self.present(
            page, SELECTORS["password"]
        ):
            return FlowResult(
                FlowStatus.FAILED,
                f"Workday sign-in for {tenant} failed; sign in on the company site, "
                "then run `connect workday --url <job URL>`.",
            )
        return None

    async def _fill_known(self, ctx: ApplyContext) -> None:
        """My Information fields by automation id (labels there are generic)."""
        info = ctx.profile.personal_info
        first, _, last = info.full_name.partition(" ")
        city = (info.location or "").split(",")[0].strip()
        values = {
            "first_name": first,
            "last_name": last.strip(),
            "city": city,
            "phone": info.phone or "",
        }
        for key, value in values.items():
            selector = SELECTORS[key]
            if not value or not await self.present(ctx.page, selector):
                continue
            locator = ctx.page.locator(selector).first
            try:
                if not (await locator.input_value()):
                    await locator.fill(value)
            except Exception:
                continue
        if await self.present(ctx.page, SELECTORS["terms_checkbox"]) and ctx.options.accept_terms:
            await ctx.page.locator(SELECTORS["terms_checkbox"]).first.check()
        if await self.present(ctx.page, SELECTORS["resume_upload"]):
            try:
                await ctx.upload(SELECTORS["resume_upload"], FormFieldType.RESUME_UPLOAD)
            except Exception as exc:
                await ctx.emit("upload_warning", f"Resume upload failed: {exc}")
