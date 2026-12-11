"""Portal adapter architecture: `PortalAdapter` (the extension point) + a
self-registration registry, mirroring Sprint 4/7/8's provider/node
registries (`app.llm.registry`, `app.job_discovery.providers.base`,
`app.graph.registry`).

Multi-step flows (LinkedIn Easy Apply, Naukri, Indeed, Foundit, Workday,
generic company sites) live in `flows/` and register into the same
registry; they are imported at the bottom of this module.

Adding a portal requires exactly one new class decorated with
`@register_portal(...)` — no change to `navigator.py`, `form_filler.py`,
`uploader.py`, or `executor.py`, all of which depend only on
`PortalAdapterProtocol`.

Selectors below are best-effort, documented defaults for each platform's
*typical* DOM — real employer career pages customize styling/markup, so
production use should expect to override `field_selectors` per posting
where needed. This module never falls back to guessing at unknown
selectors; unknown questions are surfaced by `form_filler.py`, not here.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable

from playwright.async_api import Page

from app.browser_automation.exceptions import PortalNotSupportedError
from app.browser_automation.models import FormFieldType, PortalType

_PORTAL_REGISTRY: dict[PortalType, type["PortalAdapter"]] = {}


def register_portal(
    portal_type: PortalType,
) -> Callable[[type["PortalAdapter"]], type["PortalAdapter"]]:
    """Class decorator that registers a `PortalAdapter` subclass under `portal_type`."""

    def decorator(adapter_cls: type["PortalAdapter"]) -> type["PortalAdapter"]:
        _PORTAL_REGISTRY[portal_type] = adapter_cls
        return adapter_cls

    return decorator


def get_portal_adapter(portal_type: PortalType) -> "PortalAdapter":
    """Instantiate the adapter registered for `portal_type`.

    Raises `PortalNotSupportedError` if no adapter is registered.
    """
    try:
        return _PORTAL_REGISTRY[portal_type]()
    except KeyError as exc:
        raise PortalNotSupportedError(
            f"No adapter registered for portal '{portal_type.value}'."
        ) from exc


def available_portals() -> list[PortalType]:
    """Every currently registered portal, sorted by name."""
    return sorted(_PORTAL_REGISTRY, key=lambda portal: portal.value)


def labelled(*texts: str, tag: str = "input") -> str:
    """First `<tag>` whose `<label for=...>` contains any of `texts`.

    Custom questions on Greenhouse/Ashby forms get generated ids
    (`question_68660100`, UUIDs), so the visible label is the only stable
    handle. Wrapped in `(...)[1]` so it never matches more than one element.
    """
    conditions = " or ".join(f"contains(normalize-space(.), '{t}')" for t in texts)
    return f"xpath=(//{tag}[@id=//label[{conditions}]/@for])[1]"


class PortalAdapter(ABC):
    """Contract every concrete job-portal adapter must implement."""

    @property
    @abstractmethod
    def portal_type(self) -> PortalType: ...

    @property
    @abstractmethod
    def field_selectors(self) -> dict[FormFieldType, str]:
        """Known form-field CSS selectors for this portal's application form."""

    @abstractmethod
    async def is_logged_in(self, page: Page) -> bool:
        """Whether the current page shows the user as authenticated."""

    @abstractmethod
    async def find_apply_button(self, page: Page) -> str | None:
        """The CSS selector of the Apply button/link, or `None` if not present."""

    @abstractmethod
    async def submit(self, page: Page) -> None:
        """Click the final submit control for this portal's application form."""

    @abstractmethod
    async def detect_success(self, page: Page) -> bool:
        """Whether the page indicates the application was submitted successfully."""

    async def extract_application_id(self, page: Page) -> str | None:
        """Best-effort application/confirmation id. `None` if this portal exposes none."""
        return None


@register_portal(PortalType.GREENHOUSE)
class GreenhouseAdapter(PortalAdapter):
    """Greenhouse job boards embed the application form directly on the job page."""

    _APPLY_BUTTON_SELECTOR = "a:has-text('Apply for this job')"
    _SUBMIT_SELECTOR = "button:has-text('Submit application'), button#submit_app, input#submit_app"
    _SUCCESS_SELECTOR = "text=/thank you for (applying|your interest)/i"
    _LOGGED_IN_SELECTOR = "a:has-text('Sign out')"

    _FIELD_SELECTORS: dict[FormFieldType, str] = {
        FormFieldType.FIRST_NAME: "#first_name",
        FormFieldType.LAST_NAME: "#last_name",
        FormFieldType.EMAIL: "#email",
        FormFieldType.PHONE: "#phone",
        FormFieldType.ADDRESS: "#candidate-location",
        FormFieldType.LINKEDIN_URL: labelled("LinkedIn"),
        FormFieldType.PORTFOLIO_URL: labelled("Website", "Portfolio", "GitHub"),
        FormFieldType.CURRENT_COMPANY: labelled("current or previous employer", "Current Company"),
        FormFieldType.CURRENT_TITLE: labelled("current or previous job title", "Current Title"),
        FormFieldType.WORK_AUTHORIZATION: "select[id*='work_authorization']",
        FormFieldType.VISA_SPONSORSHIP: "select[id*='visa_sponsorship']",
        FormFieldType.NOTICE_PERIOD: "input[id*='notice_period']",
        FormFieldType.SALARY_EXPECTATION: "input[id*='salary_expectation']",
        FormFieldType.RESUME_UPLOAD: "input#resume",
        FormFieldType.COVER_LETTER_UPLOAD: "input#cover_letter",
    }

    @property
    def portal_type(self) -> PortalType:
        return PortalType.GREENHOUSE

    @property
    def field_selectors(self) -> dict[FormFieldType, str]:
        return dict(self._FIELD_SELECTORS)

    async def is_logged_in(self, page: Page) -> bool:
        return await page.locator(self._LOGGED_IN_SELECTOR).count() > 0

    async def find_apply_button(self, page: Page) -> str | None:
        if await page.locator(self._APPLY_BUTTON_SELECTOR).count() > 0:
            return self._APPLY_BUTTON_SELECTOR
        return None

    async def submit(self, page: Page) -> None:
        await page.click(self._SUBMIT_SELECTOR)

    async def detect_success(self, page: Page) -> bool:
        return await page.locator(self._SUCCESS_SELECTOR).count() > 0


@register_portal(PortalType.LEVER)
class LeverAdapter(PortalAdapter):
    """Lever job postings link to a separate `/apply` page for the application form."""

    _APPLY_BUTTON_SELECTOR = "a.postings-btn"
    _SUBMIT_SELECTOR = "button#btn-submit, button.template-btn-submit"
    _SUCCESS_SELECTOR = "text=/application submitted|thank you for applying/i"
    _LOGGED_IN_SELECTOR = "a:has-text('Log out')"

    _FIELD_SELECTORS: dict[FormFieldType, str] = {
        FormFieldType.FULL_NAME: "input[name='name']",
        FormFieldType.EMAIL: "input[name='email']",
        FormFieldType.PHONE: "input[name='phone']",
        FormFieldType.ADDRESS: "input[name='location']",
        FormFieldType.LINKEDIN_URL: "input[name='urls[LinkedIn]']",
        FormFieldType.PORTFOLIO_URL: "input[name='urls[Portfolio]']",
        FormFieldType.CURRENT_COMPANY: "input[name='org']",
        FormFieldType.WORK_AUTHORIZATION: "select[name*='work_authorization']",
        FormFieldType.VISA_SPONSORSHIP: "select[name*='visa']",
        FormFieldType.NOTICE_PERIOD: "input[name*='notice_period']",
        FormFieldType.SALARY_EXPECTATION: "input[name*='salary']",
        FormFieldType.RESUME_UPLOAD: "input[name='resume']",
        FormFieldType.COVER_LETTER_UPLOAD: "input[name='coverLetter']",
    }

    @property
    def portal_type(self) -> PortalType:
        return PortalType.LEVER

    @property
    def field_selectors(self) -> dict[FormFieldType, str]:
        return dict(self._FIELD_SELECTORS)

    async def is_logged_in(self, page: Page) -> bool:
        return await page.locator(self._LOGGED_IN_SELECTOR).count() > 0

    async def find_apply_button(self, page: Page) -> str | None:
        if await page.locator(self._APPLY_BUTTON_SELECTOR).count() > 0:
            return self._APPLY_BUTTON_SELECTOR
        return None

    async def submit(self, page: Page) -> None:
        await page.click(self._SUBMIT_SELECTOR)

    async def detect_success(self, page: Page) -> bool:
        return await page.locator(self._SUCCESS_SELECTOR).count() > 0


@register_portal(PortalType.ASHBY)
class AshbyAdapter(PortalAdapter):
    """Ashby job boards render the application form in-page via a JS app."""

    _APPLY_BUTTON_SELECTOR = "button:has-text('Apply for this Job')"
    _SUBMIT_SELECTOR = "button:has-text('Submit Application')"
    _SUCCESS_SELECTOR = "text=/application (has been |was )?(submitted|received)/i"
    _LOGGED_IN_SELECTOR = "button:has-text('Sign out')"

    _FIELD_SELECTORS: dict[FormFieldType, str] = {
        FormFieldType.FULL_NAME: "#_systemfield_name",
        FormFieldType.EMAIL: "#_systemfield_email",
        FormFieldType.PHONE: labelled("Phone"),
        FormFieldType.ADDRESS: "#_systemfield_location",
        FormFieldType.LINKEDIN_URL: labelled("LinkedIn"),
        FormFieldType.PORTFOLIO_URL: labelled("Website", "Portfolio", "GitHub"),
        FormFieldType.CURRENT_COMPANY: labelled("Current Company", "Current Employer"),
        FormFieldType.WORK_AUTHORIZATION: "select[name*='workAuthorization']",
        FormFieldType.VISA_SPONSORSHIP: "input[name*='visaSponsorship']",
        FormFieldType.NOTICE_PERIOD: "input[name*='noticePeriod']",
        FormFieldType.SALARY_EXPECTATION: "input[name*='compensation']",
        FormFieldType.RESUME_UPLOAD: "#_systemfield_resume",
        FormFieldType.COVER_LETTER_UPLOAD: labelled("Cover Letter"),
    }

    @property
    def portal_type(self) -> PortalType:
        return PortalType.ASHBY

    @property
    def field_selectors(self) -> dict[FormFieldType, str]:
        return dict(self._FIELD_SELECTORS)

    async def is_logged_in(self, page: Page) -> bool:
        return await page.locator(self._LOGGED_IN_SELECTOR).count() > 0

    async def find_apply_button(self, page: Page) -> str | None:
        if await page.locator(self._APPLY_BUTTON_SELECTOR).count() > 0:
            return self._APPLY_BUTTON_SELECTOR
        return None

    async def submit(self, page: Page) -> None:
        await page.click(self._SUBMIT_SELECTOR)

    async def detect_success(self, page: Page) -> bool:
        return await page.locator(self._SUCCESS_SELECTOR).count() > 0


# Multi-step flow adapters register themselves on import (they subclass
# `PortalAdapter`, so this must come after its definition).
from app.browser_automation import flows as _flows  # noqa: E402,F401
from app.browser_automation.flows.linkedin import LinkedInEasyApplyAdapter  # noqa: E402

__all__ = [
    "AshbyAdapter",
    "GreenhouseAdapter",
    "LeverAdapter",
    "LinkedInEasyApplyAdapter",
    "PortalAdapter",
    "available_portals",
    "get_portal_adapter",
    "labelled",
    "register_portal",
]
