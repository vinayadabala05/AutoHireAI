"""Routing each discovered job to the right browser portal adapter.

`JobDispatcher` (Sprint 11) is constructed with one fixed `PortalType`, but
a single scan returns jobs from Greenhouse, Lever, Ashby and Workable
boards at once. Everything here exists so the autopilot can pick the
portal per job:

- `BoardStampingProvider` wraps a Sprint 7 provider and records which
  provider/board each job came from in `job.metadata` (the providers
  themselves only store their vendor id).
- `detect_portal()` maps a job to a `PortalType`, or `None` when no browser
  adapter exists for it (e.g. Workable).
- `resolve_application_url()` turns a posting URL into the URL of the
  actual application form, since some companies point Greenhouse postings
  at their own careers site, which embeds the form in an iframe.
- `TolerantNavigator` accepts pages where the form is already on screen
  and there's no separate Apply button to click.
"""

from urllib.parse import urlparse

from playwright.async_api import Page

from app.browser_automation.exceptions import NavigationError
from app.browser_automation.interfaces import PortalAdapterProtocol
from app.browser_automation.models import FormFieldType, PortalType
from app.browser_automation.navigator import Navigator
from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import BaseJobProvider
from app.models.enums import JobSource

PROVIDER_KEY = "autopilot_provider"
BOARD_TOKEN_KEY = "autopilot_board_token"

_PROVIDER_PORTALS: dict[str, PortalType] = {
    JobProviderName.GREENHOUSE.value: PortalType.GREENHOUSE,
    JobProviderName.LEVER.value: PortalType.LEVER,
    JobProviderName.ASHBY.value: PortalType.ASHBY,
}

_HOST_PORTALS: dict[str, PortalType] = {
    "greenhouse.io": PortalType.GREENHOUSE,
    "lever.co": PortalType.LEVER,
    "ashbyhq.com": PortalType.ASHBY,
}


class BoardStampingProvider(BaseJobProvider):
    """Delegates to `inner` and stamps provider + board token onto every job."""

    def __init__(self, inner: BaseJobProvider) -> None:
        super().__init__(inner.board_token, inner.timeout_seconds)
        self._inner = inner

    @property
    def provider_name(self) -> JobProviderName:
        return self._inner.provider_name

    @property
    def source(self) -> JobSource:
        return self._inner.source

    async def fetch_jobs(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        jobs = await self._inner.fetch_jobs(query)
        return [
            job.model_copy(
                update={
                    "metadata": {
                        **job.metadata,
                        PROVIDER_KEY: self.provider_name.value,
                        BOARD_TOKEN_KEY: self.board_token,
                    }
                }
            )
            for job in jobs
        ]


def detect_portal(job: DiscoveredJob) -> PortalType | None:
    provider = job.metadata.get(PROVIDER_KEY)
    if isinstance(provider, str) and provider in _PROVIDER_PORTALS:
        return _PROVIDER_PORTALS[provider]
    host = (urlparse(job.source_url).hostname or "").lower()
    for domain, portal in _HOST_PORTALS.items():
        if host == domain or host.endswith("." + domain):
            return portal
    return None


def resolve_application_url(job: DiscoveredJob) -> str:
    portal = detect_portal(job)
    url = job.source_url.rstrip("/")
    if portal is PortalType.GREENHOUSE:
        token = job.metadata.get(BOARD_TOKEN_KEY)
        greenhouse_id = job.metadata.get("greenhouse_id")
        if token and greenhouse_id:
            # The embed URL always serves the bare form; hosted board pages may
            # redirect to a company careers site (e.g. Stripe -> stripe.com).
            return (
                f"https://job-boards.greenhouse.io/embed/job_app?for={token}&token={greenhouse_id}"
            )
        return job.source_url
    if portal is PortalType.LEVER and not url.endswith("/apply"):
        return f"{url}/apply"
    if portal is PortalType.ASHBY and not url.endswith("/application"):
        return f"{url}/application"
    return job.source_url


class TolerantNavigator(Navigator):
    """Like `Navigator`, but fine with forms that are already on the page."""

    async def click_apply(self, page: Page, adapter: PortalAdapterProtocol) -> None:
        if await adapter.find_apply_button(page) is not None:
            await super().click_apply(page, adapter)
            return
        resume_selector = adapter.field_selectors.get(FormFieldType.RESUME_UPLOAD)
        if resume_selector and await page.locator(resume_selector).count() > 0:
            return  # the application form is already open
        raise NavigationError(
            f"Found neither an Apply button nor an application form for "
            f"portal '{adapter.portal_type.value}'."
        )


_UNANSWERED_REQUIRED_JS = """() => {
  const clean = (t) => (t || '').replace(/\\s+/g, ' ').replace(/\\*/g, '').trim().slice(0, 90);
  const byIds = (ids) => (ids || '').split(/\\s+/).map(i => document.getElementById(i))
    .filter(Boolean).map(n => n.innerText).join(' ');
  const labelFor = (el) => {
    const group = el.closest('fieldset, [role=group], [role=radiogroup]');
    if ((el.type === 'checkbox' || el.type === 'radio') && group) {
      const legend = group.querySelector('legend');
      const text = (legend && legend.innerText) || byIds(group.getAttribute('aria-labelledby'))
        || group.getAttribute('aria-label');
      if (clean(text)) return clean(text);
    }
    const byFor = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    const container = el.closest('.application-question, li, [class*=question], [class*=field]');
    const containerLabel = container
      && container.querySelector('.application-label, label, legend, [class*=label]');
    return clean((byFor && byFor.innerText) || byIds(el.getAttribute('aria-labelledby'))
      || el.getAttribute('aria-label') || (containerLabel && containerLabel.innerText) || el.name);
  };
  const seen = new Set();
  const out = [];
  for (const el of document.querySelectorAll('input, select, textarea')) {
    const required = el.required || el.getAttribute('aria-required') === 'true';
    if (!required || el.disabled || el.type === 'hidden' || el.type === 'file') continue;
    if (el.offsetParent === null && el.type !== 'checkbox' && el.type !== 'radio') continue;
    let answered;
    if (el.type === 'checkbox' || el.type === 'radio') {
      answered = !!document.querySelector(`[name="${CSS.escape(el.name)}"]:checked`);
    } else {
      answered = !!(el.value && el.value.trim());
      // react-select style comboboxes keep the chosen value outside the <input>
      const box = el.closest('[class*="select__control"], [class*="select-shell"]');
      if (!answered && box && box.querySelector('[class*="single-value"], [class*="multi-value"]')) answered = true;
    }
    const key = el.name || el.id || labelFor(el);
    if (!answered && !seen.has(key)) { seen.add(key); out.push(labelFor(el)); }
  }
  return out;
}"""


async def unanswered_required_fields(page: Page) -> list[str]:
    """Labels of required form fields that are still empty on the page.

    The form filler only knows a fixed set of fields; employers add their
    own required questions. Checking the live page before submitting means
    an incomplete application is never sent.
    """
    try:
        labels: list[str] = await page.evaluate(_UNANSWERED_REQUIRED_JS)
    except Exception:
        return []
    return [label for label in labels if label]
