"""Screening answers with memory, like a human assistant would keep.

Answer priority for every question on a form:

1. **profile**      - `CareerProfile` facts (name, email, phone, location,
                      links, current company/title, total experience).
2. **form_answers** - `AutopilotConfig.form_answers` (`FormFillOptions`):
                      work authorization, sponsorship, notice period,
                      salary/CTC, terms consent, and `custom_answers`.
3. **remembered**   - `data/autopilot/answers.json`: answers you gave
                      before, keyed by normalised question text.
4. **ai**           - the LLM, only for low-risk *free-text* questions, only
                      from profile facts, only above a confidence threshold.
                      Never for legal / yes-no eligibility questions.
5. otherwise the question is left unanswered and reported, never guessed.

Answers you supply for pending questions (`AnswerMemory.remember`) are used
for the same question on every later form.
"""

import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from loguru import logger
from pydantic import BaseModel, Field

from app.browser_automation.field_matching import (
    FORM_ANSWER_FIELDS,
    PROFILE_FIELDS,
    UPLOAD_FIELDS,
    FieldHints,
    classify_field,
    is_legal_question,
    profile_values,
    yes_no_value,
)
from app.browser_automation.models import FormFieldType, FormFillOptions
from app.career_profile.models import CareerProfile


class AnswerSource(StrEnum):
    PROFILE = "profile"
    FORM_ANSWERS = "form_answers"
    REMEMBERED = "remembered"
    AI = "ai"


class ScreeningQuestion(BaseModel):
    """One question on a form, as found on the page."""

    label: str
    input_type: str = "text"  # text | textarea | number | select | radio | checkbox | ...
    options: list[str] = Field(default_factory=list)
    required: bool = False
    name: str = ""
    id: str = ""
    placeholder: str = ""
    aria_label: str = ""
    selector: str = ""
    option_selectors: list[str] = Field(default_factory=list)
    value: str = ""

    @property
    def key(self) -> str:
        return normalise_question(self.label or self.aria_label or self.placeholder or self.name)

    @property
    def hints(self) -> FieldHints:
        return FieldHints(
            label=self.label,
            name=self.name,
            id=self.id,
            placeholder=self.placeholder,
            aria_label=self.aria_label,
            input_type=self.input_type,
        )

    @property
    def is_choice(self) -> bool:
        return bool(self.options) or self.input_type in {"select", "radio", "checkbox"}


class ScreeningAnswer(BaseModel):
    question: str
    answer: str
    source: AnswerSource
    field: FormFieldType | None = None
    confidence: float | None = None


def normalise_question(text: str) -> str:
    """Lowercase, drop punctuation/asterisks/extra spaces: the memory key."""
    text = re.sub(r"\(\s*(required|optional)\s*\)", " ", (text or "").lower())
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


_YES = {"yes", "y", "true", "1", "i do", "i am", "i agree", "agree", "accept"}
_NO = {"no", "n", "false", "0", "i do not", "i am not", "decline"}
_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-|to|–)\s*(\d+(?:\.\d+)?)")
_PLUS = re.compile(r"(\d+(?:\.\d+)?)\s*\+|(?:more than|over|above)\s*(\d+(?:\.\d+)?)", re.I)
_LESS = re.compile(r"(?:less than|under|below|<)\s*(\d+(?:\.\d+)?)", re.I)
_NUMBER = re.compile(r"^\s*(\d+(?:\.\d+)?)")


def match_option(answer: str, options: list[str]) -> str | None:
    """The option that `answer` means, or `None` if no option clearly matches."""
    if not options:
        return answer
    norm = normalise_question(answer)
    by_norm = {normalise_question(o): o for o in options}
    if norm in by_norm:
        return by_norm[norm]
    if norm in _YES or norm in _NO:
        wanted = _YES if norm in _YES else _NO
        hits = [o for o in options if normalise_question(o).split(" ")[0] in wanted]
        if len(hits) == 1:
            return hits[0]
    starts = [o for n, o in by_norm.items() if n and (n.startswith(norm) or norm.startswith(n))]
    if len(starts) == 1 and norm:
        return starts[0]
    number = _NUMBER.match(answer or "")
    if number:
        value = float(number.group(1))
        for option in options:
            if (m := _RANGE.search(option)) and float(m.group(1)) <= value <= float(m.group(2)):
                return option
            if (m := _PLUS.search(option)) and value >= float(m.group(1) or m.group(2)):
                return option
            if (m := _LESS.search(option)) and value < float(m.group(1)):
                return option
    contains = [o for n, o in by_norm.items() if norm and n and (norm in n or n in norm)]
    return contains[0] if len(contains) == 1 else None


class RememberedAnswer(BaseModel):
    question: str
    answer: str
    options: list[str] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class AnswerMemory:
    """`data/autopilot/answers.json`: your answers, keyed by normalised question."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def all(self) -> dict[str, RememberedAnswer]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            logger.warning("Answer memory at {} is unreadable; ignoring it.", self.path)
            return {}
        return {k: RememberedAnswer.model_validate(v) for k, v in raw.get("answers", {}).items()}

    def lookup(self, question: str, options: list[str] | None = None) -> str | None:
        remembered = self.all().get(normalise_question(question))
        if remembered is None:
            return None
        return match_option(remembered.answer, options or [])

    def remember(self, question: str, answer: str, options: list[str] | None = None) -> None:
        answers = self.all()
        answers[normalise_question(question)] = RememberedAnswer(
            question=question, answer=answer, options=list(options or [])
        )
        self._save(answers)

    def forget(self, question: str) -> bool:
        answers = self.all()
        removed = answers.pop(normalise_question(question), None) is not None
        if removed:
            self._save(answers)
        return removed

    def _save(self, answers: dict[str, RememberedAnswer]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "answers": {k: v.model_dump(mode="json") for k, v in answers.items()},
        }
        self.path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


class AIAnswerProvider(Protocol):
    async def answer(self, question: ScreeningQuestion, facts: str) -> tuple[str, float] | None:
        """`(answer, confidence 0-1)` using only `facts`, or `None`."""


_FREE_TEXT_TYPES = {"text", "textarea", ""}


class ScreeningAnswerer:
    def __init__(
        self,
        profile: CareerProfile,
        options: FormFillOptions | None = None,
        memory: AnswerMemory | None = None,
        ai: AIAnswerProvider | None = None,
        ai_min_confidence: float = 0.75,
    ) -> None:
        self._profile = profile
        self._options = options or FormFillOptions()
        self._memory = memory
        self._ai = ai
        self._ai_min_confidence = ai_min_confidence
        self._values = profile_values(profile, self._options)
        self._custom = {normalise_question(k): v for k, v in self._options.custom_answers.items()}

    def answer_known(self, question: ScreeningQuestion) -> ScreeningAnswer | None:
        """Steps 1-3 (profile, form answers, memory): deterministic, no LLM."""
        field = classify_field(question.hints)
        if field in UPLOAD_FIELDS:
            return None
        label = question.label or question.hints.display
        if field is not None:
            value = self._values.get(field)
            if question.is_choice and question.options:
                yes_no = yes_no_value(field, self._options)
                chosen = match_option(value, question.options) if value else None
                if chosen is None and yes_no is not None:
                    chosen = match_option(yes_no, question.options)
                value = chosen
            elif question.input_type == "checkbox":
                value = yes_no_value(field, self._options) if field in FORM_ANSWER_FIELDS else None
            if value:
                source = (
                    AnswerSource.PROFILE if field in PROFILE_FIELDS else AnswerSource.FORM_ANSWERS
                )
                return ScreeningAnswer(question=label, answer=value, source=source, field=field)

        custom = self._custom.get(question.key)
        if custom is not None:
            chosen = match_option(custom, question.options) if question.options else custom
            if chosen:
                return ScreeningAnswer(
                    question=label, answer=chosen, source=AnswerSource.FORM_ANSWERS, field=field
                )

        if self._memory is not None:
            remembered = self._memory.lookup(label, question.options)
            if remembered:
                return ScreeningAnswer(
                    question=label, answer=remembered, source=AnswerSource.REMEMBERED, field=field
                )
        return None

    async def answer(self, question: ScreeningQuestion) -> ScreeningAnswer | None:
        known = self.answer_known(question)
        if known is not None:
            return known
        if not self.ai_allowed(question):
            return None
        assert self._ai is not None
        try:
            result = await self._ai.answer(question, profile_facts(self._profile))
        except Exception as exc:
            logger.warning("AI answer failed for '{}': {}", question.label, exc)
            return None
        if result is None:
            return None
        text, confidence = result
        if not text.strip() or confidence < self._ai_min_confidence:
            return None
        return ScreeningAnswer(
            question=question.label,
            answer=text.strip(),
            source=AnswerSource.AI,
            confidence=confidence,
        )

    def ai_allowed(self, question: ScreeningQuestion) -> bool:
        """Only low-risk free-text questions; never legal / eligibility / choice questions."""
        if self._ai is None or question.is_choice:
            return False
        if question.input_type not in _FREE_TEXT_TYPES:
            return False
        text = " ".join([question.label, question.aria_label, question.placeholder])
        if is_legal_question(text) or classify_field(question.hints) is not None:
            return False
        return bool(question.label.strip())


def profile_facts(profile: CareerProfile) -> str:
    info = profile.personal_info
    lines = [f"Name: {info.full_name}"]
    if info.headline:
        lines.append(f"Headline: {info.headline}")
    if info.location:
        lines.append(f"Location: {info.location}")
    if info.summary:
        lines.append(f"Summary: {info.summary}")
    for exp in profile.experience[:6]:
        end = "present" if exp.is_current or not exp.end_date else exp.end_date.isoformat()
        lines.append(f"Experience: {exp.title} at {exp.company_name} ({exp.start_date} - {end})")
        lines.extend(f"  - {a}" for a in exp.achievements[:3])
    for edu in profile.education[:3]:
        lines.append(f"Education: {edu.degree} {edu.field_of_study or ''}, {edu.institution}")
    for project in profile.projects[:4]:
        lines.append(f"Project: {project.name}: {project.description or ''}")
    if profile.skills:
        lines.append("Skills: " + ", ".join(skill.name for skill in profile.skills[:40]))
    return "\n".join(lines)


_AI_SYSTEM = (
    "You fill in job application questions for a candidate. Use ONLY the candidate facts "
    "given. Never invent employers, dates, numbers, skills, or personal circumstances. "
    "Answer in the first person, plainly, in at most 120 words. If the facts do not "
    "support an answer, set confidence to 0. Reply with JSON only: "
    '{"answer": "...", "confidence": 0.0-1.0}'
)


class LLMAnswerProvider:
    """`AIAnswerProvider` backed by the project's `LLMService`."""

    def __init__(self, llm_service: object) -> None:
        self._llm = llm_service

    async def answer(self, question: ScreeningQuestion, facts: str) -> tuple[str, float] | None:
        from app.llm.models import LLMRequest

        request = LLMRequest(
            system_prompt=_AI_SYSTEM,
            prompt=f"Candidate facts:\n{facts}\n\nQuestion: {question.label}",
            temperature=0.2,
            max_tokens=400,
        )
        response = await self._llm.generate(request)  # type: ignore[attr-defined]
        match = re.search(r"\{.*\}", response.content, re.S)
        if not match:
            return None
        data = json.loads(match.group(0))
        return str(data.get("answer") or ""), float(data.get("confidence") or 0.0)
