"""Turns (`CareerProfile`, `ResumeBlueprint`, `ResumeDocument`) + job/company
context into a `CoverLetterDocument`.

This is the only module in `app/cover_letter/` that talks to `LLMService`
(Sprint 4) — every other module here is a pure transform. Only the `Body`
section is LLM-generated (via `prompts/cover_letter/generate_cover_letter.txt`,
the one cover letter prompt Sprint 4 shipped); `Greeting`, `Closing`, and
`Signature` are built deterministically, so most of the document stays
reproducible without mocking the LLM for the whole document — the same
convention `app.resume.generator.ResumeGenerator` established.

The `career_summary` fed to the LLM is built from an already-generated
`ResumeDocument` (Sprint 5), not re-derived from `CareerProfile` — Sprint 6
is explicitly a consumer of Sprint 5's output, not a second resume
summarizer.
"""

from datetime import UTC, datetime

from app.career_profile.models import CareerProfile
from app.cover_letter.models import (
    CoverLetterDocument,
    CoverLetterSection,
    CoverLetterSectionType,
    CoverLetterTemplate,
)
from app.cover_letter.templates import get_template_spec
from app.intelligence.models import ResumeBlueprint
from app.llm.models import LLMRequest
from app.llm.service import LLMService
from app.resume.models import ResumeDocument

_MAX_SECTION_CHARS = 400


def _contact_line(profile: CareerProfile) -> str:
    info = profile.personal_info
    parts = [info.email]
    if info.phone:
        parts.append(info.phone)
    if info.location:
        parts.append(info.location)
    return " | ".join(parts)


def _career_summary(
    resume_document: ResumeDocument, blueprint: ResumeBlueprint, template: CoverLetterTemplate
) -> str:
    spec = get_template_spec(template)
    fragments: list[str] = []
    for section_type in spec.emphasize_resume_sections:
        section = resume_document.section(section_type)
        if section is None:
            continue
        content = section.content.strip()
        if not content:
            continue
        fragments.append(content[:_MAX_SECTION_CHARS])
    if blueprint.recommended_skills:
        fragments.append("Key skills: " + ", ".join(blueprint.recommended_skills))
    return "\n\n".join(fragments) if fragments else "No prior background on file."


_DAYS_PER_YEAR = 365.25
_MAX_ACHIEVEMENTS = 2
_MAX_SKILLS = 6


def _sentence_fragment(text: str) -> str:
    """Lower-case the first letter so a bullet reads mid-sentence ("Cut p95..."
    -> "cut p95..."), but leave acronyms ("AWS ...") alone; drop a trailing period."""
    text = text.strip().rstrip(".")
    if len(text) > 1 and text[0].isupper() and not text[1].isupper():
        return text[0].lower() + text[1:]
    return text


def _with_article(phrase: str) -> str:
    """"job-search platform" -> "a job-search platform"; leaves "an app"/"the tool" as is."""
    first = phrase.split(" ", 1)[0].lower()
    if first in {"a", "an", "the", "my", "our"}:
        return phrase
    return ("an " if phrase[:1].lower() in "aeiou" else "a ") + phrase


def _join_words(items: list[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def _years_of_experience(profile: CareerProfile) -> int:
    today = datetime.now(UTC).date()
    days = sum(
        max(
            0,
            (
                (today if exp.is_current or exp.end_date is None else exp.end_date) - exp.start_date
            ).days,
        )
        for exp in profile.experience
    )
    return int(days / _DAYS_PER_YEAR)


def _template_body(
    profile: CareerProfile, blueprint: ResumeBlueprint, company_name: str, job_title: str
) -> str:
    """A complete, plain-prose letter body built only from facts in the profile.

    Used when the LLM is not available or not wanted. Every sentence is
    grounded in profile data; paragraphs without supporting data are left out
    rather than padded.
    """
    info = profile.personal_info
    years = _years_of_experience(profile)
    background = info.headline or "software professional"
    experience_phrase = f" with {years} years of experience" if years >= 1 else ""
    paragraphs = [
        f"I am writing to apply for the {job_title} position at {company_name}. "
        f"I am a {background.strip().lower()}{experience_phrase}, and this role is a "
        "strong match for the work I do best."
    ]

    recent = sorted(
        profile.experience, key=lambda exp: (exp.is_current, exp.start_date), reverse=True
    )
    if recent:
        exp = recent[0]
        verb = "I work" if exp.is_current else "I worked"
        sentence = f"{verb} as {exp.title} at {exp.company_name}"
        achievements = [_sentence_fragment(a) for a in exp.achievements[:_MAX_ACHIEVEMENTS] if a]
        if achievements:
            sentence += f", where I {_join_words(achievements)}"
        elif exp.description:
            sentence += f", where I {_sentence_fragment(exp.description)}"
        paragraphs.append(sentence + ".")

    recommended = {p.name.strip().lower() for p in blueprint.recommended_projects}
    projects = [p for p in profile.projects if p.name.strip().lower() in recommended] or list(
        profile.projects
    )
    if projects:
        project = projects[0]
        sentence = f"I also built {project.name}"
        if project.description:
            sentence += f", {_with_article(_sentence_fragment(project.description))}"
        paragraphs.append(sentence + ".")

    skills = (
        blueprint.recommended_skills[:_MAX_SKILLS] or [s.name for s in profile.skills][:_MAX_SKILLS]
    )
    if skills:
        paragraphs.append(
            f"The role calls for experience with {_join_words(skills)}, which I use in my "
            "day-to-day work."
        )

    paragraphs.append(
        f"I would welcome the opportunity to discuss how I can contribute to {company_name}. "
        "Thank you for your time and consideration."
    )
    return "\n\n".join(paragraphs)


def _greeting_content(hiring_manager: str | None) -> str:
    recipient = hiring_manager or "Hiring Manager"
    return f"Dear {recipient},"


def _closing_content(template: CoverLetterTemplate) -> str:
    return get_template_spec(template).closing_phrase


def _signature_content(profile: CareerProfile) -> str:
    return profile.personal_info.full_name


class CoverLetterGenerator:
    """Async pipeline turning (profile, blueprint, resume document, job context)
    into a `CoverLetterDocument`.
    """

    def __init__(self, llm_service: LLMService) -> None:
        self._llm = llm_service

    async def generate(
        self,
        profile: CareerProfile,
        blueprint: ResumeBlueprint,
        resume_document: ResumeDocument,
        company_name: str,
        job_title: str,
        job_description: str = "",
        template: CoverLetterTemplate = CoverLetterTemplate.SOFTWARE_ENGINEER,
        hiring_manager: str | None = None,
        enhance_with_llm: bool = True,
    ) -> CoverLetterDocument:
        if enhance_with_llm:
            career_summary = _career_summary(resume_document, blueprint, template)
            body_content = await self._body_content(
                profile, company_name, job_title, job_description, career_summary, True
            )
        else:
            body_content = _template_body(profile, blueprint, company_name, job_title)

        sections = [
            CoverLetterSection(
                section_type=CoverLetterSectionType.GREETING,
                title=CoverLetterSectionType.GREETING.value,
                content=_greeting_content(hiring_manager),
                order=0,
            ),
            CoverLetterSection(
                section_type=CoverLetterSectionType.BODY,
                title=CoverLetterSectionType.BODY.value,
                content=body_content,
                order=1,
            ),
            CoverLetterSection(
                section_type=CoverLetterSectionType.CLOSING,
                title=CoverLetterSectionType.CLOSING.value,
                content=_closing_content(template),
                order=2,
            ),
            CoverLetterSection(
                section_type=CoverLetterSectionType.SIGNATURE,
                title=CoverLetterSectionType.SIGNATURE.value,
                content=_signature_content(profile),
                order=3,
            ),
        ]

        return CoverLetterDocument(
            full_name=profile.personal_info.full_name,
            contact_line=_contact_line(profile),
            date_line=datetime.now(UTC).strftime("%B %d, %Y"),
            company_name=company_name,
            hiring_manager=hiring_manager,
            job_title=job_title,
            template=template,
            sections=sections,
            generated_at=datetime.now(UTC),
            metadata={"match_score": blueprint.match_score},
        )

    async def _body_content(
        self,
        profile: CareerProfile,
        company_name: str,
        job_title: str,
        job_description: str,
        career_summary: str,
        enhance_with_llm: bool,
    ) -> str:
        if not enhance_with_llm:
            return career_summary
        prompt_text = self._llm.render_prompt(
            "cover_letter",
            "generate_cover_letter",
            {
                "full_name": profile.personal_info.full_name,
                "job_title": job_title,
                "company_name": company_name,
                "career_summary": career_summary,
                "job_description": job_description,
            },
        )
        response = await self._llm.generate(LLMRequest(prompt=prompt_text))
        return response.content.strip()
