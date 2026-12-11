# ruff: noqa: E501  (the in-page JavaScript below reads better unwrapped)
"""`SmartFormFiller`: fill whatever form is on screen, by label matching.

Unlike `FormFiller` (fixed per-portal selectors), this scans the live page
(optionally inside a container such as LinkedIn's Easy Apply modal) for
every visible input/select/textarea, works out each one's question from its
label / name / placeholder / aria-label, asks `ScreeningAnswerer` for an
answer, and fills it. File inputs are matched to the resume or cover
letter. Every element found is tagged with a `data-autohire-id` attribute,
so the returned selectors are exact and stable for the rest of the step.

The result lists every answer with its source, and the *required*
questions that were left empty, so the caller can stop (`needs_answers`)
instead of submitting an incomplete application.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger
from playwright.async_api import Page

from app.browser_automation.answers import ScreeningAnswer, ScreeningAnswerer, ScreeningQuestion
from app.browser_automation.field_matching import classify_field
from app.browser_automation.models import FormFieldType

SCAN_FIELDS_JS = r"""(scope) => {
  const root = scope ? document.querySelector(scope) : document;
  if (!root) return [];
  const clean = (t) => (t || '').replace(/\s+/g, ' ').replace(/\*/g, '').trim().slice(0, 300);
  const byIds = (ids) => (ids || '').split(/\s+/).map(i => document.getElementById(i))
    .filter(Boolean).map(n => n.innerText).join(' ');
  const ownLabel = (el) => {
    const byFor = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    const wrap = el.closest('label');
    return clean((byFor && byFor.innerText) || byIds(el.getAttribute('aria-labelledby'))
      || el.getAttribute('aria-label') || (wrap && wrap.innerText) || '');
  };
  const questionLabel = (el) => {
    const group = el.closest('fieldset, [role=group], [role=radiogroup]');
    if ((el.type === 'radio' || el.type === 'checkbox') && group) {
      const legend = group.querySelector('legend');
      const text = (legend && legend.innerText) || byIds(group.getAttribute('aria-labelledby'))
        || group.getAttribute('aria-label');
      if (clean(text)) return clean(text);
    }
    const own = ownLabel(el);
    if (own && el.type !== 'radio') return own;
    const container = el.closest('.application-question, li, [class*=question], [class*=field], [class*=form-group], [data-test-form-element]');
    const containerLabel = container
      && container.querySelector('label, legend, [class*=label], [class*=title]');
    return clean((containerLabel && containerLabel.innerText) || own || el.name || '');
  };
  const isRequired = (el, label) => el.required || el.getAttribute('aria-required') === 'true'
    || /\*\s*$/.test(((el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || {}).innerText || '')
    || !!(el.closest('[class*=required]'));
  let seq = window.__autohireSeq || 0;
  const tag = (el) => {
    if (!el.dataset.autohireId) el.dataset.autohireId = String(++seq);
    return `[data-autohire-id="${el.dataset.autohireId}"]`;
  };
  const out = [];
  const groups = {};
  for (const el of root.querySelectorAll('input, select, textarea')) {
    const type = (el.type || el.tagName).toLowerCase();
    if (el.disabled || ['hidden', 'submit', 'button', 'reset', 'image', 'search'].includes(type)) continue;
    const visible = !!(el.offsetParent || el.getClientRects().length);
    if (!visible && !['file', 'radio', 'checkbox'].includes(type)) continue;
    const label = questionLabel(el);
    if (type === 'radio' || (type === 'checkbox' && el.name && root.querySelectorAll(`input[type=checkbox][name="${CSS.escape(el.name)}"]`).length > 1)) {
      const key = type + ':' + (el.name || label);
      if (!groups[key]) {
        groups[key] = {label, name: el.name || '', id: el.id || '', placeholder: '', aria_label: '',
          input_type: type, options: [], option_selectors: [], required: false, selector: tag(el), value: ''};
        out.push(groups[key]);
      }
      const g = groups[key];
      g.options.push(ownLabel(el) || el.value);
      g.option_selectors.push(tag(el));
      g.required = g.required || isRequired(el, label);
      if (el.checked) g.value = ownLabel(el) || el.value;
      continue;
    }
    const entry = {label, name: el.name || '', id: el.id || '', placeholder: el.placeholder || '',
      aria_label: el.getAttribute('aria-label') || '', input_type: el.tagName === 'SELECT' ? 'select'
      : (el.tagName === 'TEXTAREA' ? 'textarea' : type), options: [], option_selectors: [],
      required: isRequired(el, label), selector: tag(el),
      value: type === 'checkbox' ? (el.checked ? 'Yes' : '') : (type === 'file' ? (el.files && el.files.length ? 'file' : '') : (el.value || ''))};
    if (el.tagName === 'SELECT') {
      entry.options = [...el.options].map(o => clean(o.text))
        .filter(t => t && !/^(select|choose|please select|--)/i.test(t));
      if (el.selectedIndex > 0) entry.value = clean(el.options[el.selectedIndex].text); else entry.value = '';
    }
    out.push(entry);
  }
  window.__autohireSeq = seq;
  return out;
}"""

UploadFn = Callable[[str, FormFieldType], Awaitable[bool]]


@dataclass
class FillReport:
    questions: list[ScreeningQuestion] = field(default_factory=list)
    answered: list[ScreeningAnswer] = field(default_factory=list)
    unanswered: list[ScreeningQuestion] = field(default_factory=list)
    """Required questions still empty after filling."""
    uploaded: list[FormFieldType] = field(default_factory=list)
    skipped_optional: list[ScreeningQuestion] = field(default_factory=list)

    @property
    def has_form(self) -> bool:
        return bool(self.questions)

    @property
    def complete(self) -> bool:
        return not self.unanswered


async def scan_questions(page: Page, scope: str | None = None) -> list[ScreeningQuestion]:
    try:
        raw = await page.evaluate(SCAN_FIELDS_JS, scope)
    except Exception as exc:
        logger.debug("Form scan failed: {}", exc)
        return []
    return [ScreeningQuestion.model_validate(item) for item in raw or []]


class SmartFormFiller:
    def __init__(self, answerer: ScreeningAnswerer) -> None:
        self.answerer = answerer

    async def fill(
        self,
        page: Page,
        *,
        scope: str | None = None,
        upload: UploadFn | None = None,
        overwrite: bool = False,
    ) -> FillReport:
        report = FillReport()
        report.questions = await scan_questions(page, scope)
        for question in report.questions:
            if question.input_type == "file":
                await self._upload(question, upload, report)
                continue
            if question.value and not overwrite:
                continue  # pre-filled by the site (or by the user)
            answer = await self.answerer.answer(question)
            if answer is None:
                (report.unanswered if question.required else report.skipped_optional).append(
                    question
                )
                continue
            try:
                await self._apply(page, question, answer.answer)
                report.answered.append(answer)
            except Exception as exc:
                logger.info("Could not fill '{}': {}", question.label, exc)
                if question.required:
                    report.unanswered.append(question)
        return report

    async def _upload(
        self, question: ScreeningQuestion, upload: UploadFn | None, report: FillReport
    ) -> None:
        if upload is None or question.value:
            return
        kind = classify_field(question.hints) or FormFieldType.RESUME_UPLOAD
        if kind not in (FormFieldType.RESUME_UPLOAD, FormFieldType.COVER_LETTER_UPLOAD):
            if question.required:
                report.unanswered.append(question)
            return
        if kind in report.uploaded:
            return
        try:
            if await upload(question.selector, kind):
                report.uploaded.append(kind)
                return
        except Exception as exc:
            logger.info("Upload to '{}' failed: {}", question.label, exc)
        if question.required and kind is FormFieldType.RESUME_UPLOAD:
            report.unanswered.append(question)

    async def _apply(self, page: Page, question: ScreeningQuestion, answer: str) -> None:
        if question.option_selectors:
            index = _option_index(question.options, answer)
            if index is None:
                raise ValueError(f"'{answer}' is not one of {question.options}")
            await page.locator(question.option_selectors[index]).check()
            return
        locator = page.locator(question.selector)
        if question.input_type == "select":
            await locator.select_option(label=answer)
        elif question.input_type == "checkbox":
            if answer.strip().lower() in {"yes", "true", "1", "i agree", "agree"}:
                await locator.check()
            else:
                await locator.uncheck()
        else:
            await locator.fill(answer)


def _option_index(options: list[str], answer: str) -> int | None:
    for i, option in enumerate(options):
        if option == answer:
            return i
    lowered = answer.strip().lower()
    for i, option in enumerate(options):
        if option.strip().lower() == lowered:
            return i
    return None


def file_path_or_none(path: Path | str | None) -> Path | None:
    return Path(path) if path else None
