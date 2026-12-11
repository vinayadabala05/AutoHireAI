"""`ResumeTailor`: build, score, revise, re-score, keep the best honest version.

    generate (existing ResumeGenerationService + blueprint)
      -> score (AtsScorer) + naturalness (Humanizer)
      -> deterministic pass: skills reordered and job-relevant profile skills
         surfaced, matching bullets/projects moved up, summary and headline
         aligned with the candidate's closest real title, wording cleanup
      -> up to `max_rounds` LLM rounds (only with a configured LLM): rewrite
         summary and selected bullets to work in keywords the candidate
         really has and to read more naturally, then re-score
      -> stop at the target; otherwise keep the best version and explain why.

Hard rule: nothing is added that isn't in the candidate's profile. Every
LLM rewrite goes through `ProfileFacts.violations()` (scoped to the role or
project a bullet belongs to) and is discarded if it introduces a skill,
tool, number, date, degree or name the facts don't contain. As a last line
of defence the final document is compared with the starting one, and the
tailor falls back to the original if anything new slipped in.
"""

import re
from collections.abc import Callable

from loguru import logger

from app.ats.facts import ProfileFacts
from app.ats.humanizer import Humanizer, prose_lines
from app.ats.keywords import canonical, category_label, category_of, count_phrase, find_keywords
from app.ats.models import AtsReport, AtsSettings, HumanReport, TailorResult
from app.ats.scorer import AtsScorer, JobSpec, core_title, title_score
from app.autopilot.blueprint import BlueprintBuilder, to_career_context
from app.career_profile.models import CareerProfile, ExperienceProfile, ProjectProfile
from app.intelligence.models import JobPostingInput, ResumeBlueprint
from app.intelligence.resume_planner import ResumePlanner
from app.job_discovery.models import DiscoveredJob
from app.llm.service import LLMService
from app.resume.formatter import to_markdown
from app.resume.models import ResumeDocument, ResumeSectionType, ResumeTemplate
from app.resume.renderer import to_html
from app.resume.service import ResumeGenerationService

_PLACEHOLDER = re.compile(r"^_No [^_]+ on file\._$")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_FACTS_CHAR_LIMIT = 4000

Job = DiscoveredJob | JobPostingInput


class _Version:
    def __init__(self, document: ResumeDocument, ats: AtsReport, human: HumanReport | None):
        self.document = document
        self.ats = ats
        self.human = human

    @property
    def naturalness(self) -> float:
        return self.human.score if self.human else 100.0


class ResumeTailor:
    def __init__(
        self,
        resume_service: ResumeGenerationService | None = None,
        llm_service: LLMService | None = None,
        settings: AtsSettings | None = None,
        *,
        scorer: AtsScorer | None = None,
        humanizer: Humanizer | None = None,
        blueprint_builder: BlueprintBuilder | None = None,
        html_renderer: Callable[[ResumeDocument], str] | None = None,
    ) -> None:
        self._resume_service = resume_service
        self._llm = llm_service
        self.settings = settings or AtsSettings()
        self._scorer = scorer or AtsScorer()
        self._humanizer = humanizer or Humanizer()
        self._blueprints = blueprint_builder or BlueprintBuilder()
        self._html = html_renderer or (lambda doc: to_html(doc, markdown=to_markdown(doc)))

    async def tailor(
        self,
        job: Job,
        profile: CareerProfile | None = None,
        *,
        document: ResumeDocument | None = None,
        blueprint: ResumeBlueprint | None = None,
        template: ResumeTemplate = ResumeTemplate.SOFTWARE_ENGINEER,
        use_llm: bool | None = None,
    ) -> TailorResult:
        """Tailor a resume for `job`.

        Pass `document` to tailor an already generated resume, or `profile`
        alone to generate one first. With `profile`, the profile is the
        source of truth for what may be claimed; without it, the starting
        document is (it was generated from the profile).
        """
        llm_on = self._llm_available() if use_llm is None else bool(use_llm and self._llm)
        if document is None:
            document = await self._generate(job, profile, blueprint, template, llm_on)
        spec = JobSpec.from_job(job)
        original_md = to_markdown(document)
        facts = (
            ProfileFacts.from_profile(profile)
            if profile is not None
            else _facts_from_document(document)
        )
        ctx = _Context(job=job, spec=spec, facts=facts, profile=profile)

        start = self._evaluate(document, ctx)
        history = [start.ats.score]
        best = start
        rejected: list[str] = []

        current = self._evaluate(self._deterministic_pass(document, ctx, start.ats), ctx)
        history.append(current.ats.score)
        best = self._better(best, current)

        rounds = 0
        if llm_on:
            while rounds < self.settings.max_rounds and not self._met(best):
                rounds += 1
                revised = await self._llm_round(best, ctx, rejected)
                revised = self._deterministic_pass(revised, ctx, best.ats)
                current = self._evaluate(revised, ctx)
                history.append(current.ats.score)
                if current.ats.score <= best.ats.score and current.naturalness <= best.naturalness:
                    best = self._better(best, current)
                    break  # no progress; further rounds would repeat the same rewrite
                best = self._better(best, current)

        introduced = _introduced_claims(original_md, to_markdown(best.document), facts)
        if introduced:
            logger.warning("Tailoring introduced unsupported claims {}; reverting.", introduced)
            rejected.append("Final document reverted: " + "; ".join(introduced))
            best = start

        met = self._met(best)
        return TailorResult(
            document=best.document,
            markdown=to_markdown(best.document),
            ats=best.ats,
            human=best.human,
            target_score=self.settings.target_score,
            target_met=met,
            reason="" if met else self._reason(best, llm_on),
            rounds=rounds,
            score_history=history,
            rejected_rewrites=rejected,
            used_llm=llm_on,
        )

    def score(
        self, document: ResumeDocument | str, job: Job | str, profile: CareerProfile | None = None
    ) -> AtsReport:
        html = self._html(document) if isinstance(document, ResumeDocument) else None
        return self._scorer.score(document, job, profile=profile, html=html)

    # --- internals ----------------------------------------------------------

    def _llm_available(self) -> bool:
        return self._llm is not None and self._llm.provider.config.is_configured

    async def _generate(
        self,
        job: Job,
        profile: CareerProfile | None,
        blueprint: ResumeBlueprint | None,
        template: ResumeTemplate,
        use_llm: bool,
    ) -> ResumeDocument:
        if profile is None or self._resume_service is None:
            raise ValueError("Generating a resume needs both a profile and a resume service.")
        if blueprint is None:
            if isinstance(job, DiscoveredJob):
                blueprint = self._blueprints.build(job, profile)
            else:
                blueprint = ResumePlanner().plan(job, to_career_context(profile))
        description = job.description
        return await self._resume_service.generate_document(
            blueprint,
            profile,
            template=template,
            job_title=job.title,
            job_description=description,
            enhance_with_llm=use_llm,
            require_valid_inputs=False,
        )

    def _evaluate(self, document: ResumeDocument, ctx: "_Context") -> _Version:
        ats = self._scorer.score(
            document,
            ctx.job,
            facts=ctx.facts,
            profile=ctx.profile,
            html=self._html(document),
        )
        human = self._humanizer.check(to_markdown(document)) if self.settings.humanize else None
        return _Version(document, ats, human)

    def _met(self, version: _Version) -> bool:
        if version.ats.score < self.settings.target_score:
            return False
        return not self.settings.humanize or version.naturalness >= self.settings.min_naturalness

    def _better(self, a: _Version, b: _Version) -> _Version:
        def key(v: _Version) -> tuple[bool, float, float]:
            natural_ok = (
                not self.settings.humanize or v.naturalness >= self.settings.min_naturalness
            )
            return (natural_ok, v.ats.score, v.naturalness)

        return b if key(b) >= key(a) else a

    def _reason(self, version: _Version, llm_on: bool) -> str:
        parts: list[str] = []
        ats = version.ats
        if ats.score < self.settings.target_score:
            parts.append(
                f"ATS score {ats.score:g} is below the target {self.settings.target_score:g}."
            )
            if ats.missing_from_profile:
                parts.append(
                    "Keywords the job asks for that are not in your profile (not added): "
                    + ", ".join(ats.missing_from_profile)
                    + "."
                )
            weak = [
                name
                for name in ats.breakdown.weights
                if name != "hard_skills" and getattr(ats.breakdown, name) < 80
            ]
            if weak:
                parts.append("Other weak areas: " + ", ".join(weak) + ".")
        if self.settings.humanize and version.naturalness < self.settings.min_naturalness:
            parts.append(
                f"Naturalness {version.naturalness:g} is below {self.settings.min_naturalness:g}."
            )
        if not llm_on:
            parts.append("Only deterministic tailoring ran (no LLM configured).")
        return " ".join(parts)

    # --- deterministic tailoring ------------------------------------------

    def _deterministic_pass(
        self, document: ResumeDocument, ctx: "_Context", report: AtsReport
    ) -> ResumeDocument:
        weights = {k.keyword: k.weight for k in report.keywords if k.kind == "hard"}
        sections = []
        for section in document.sections:
            content = section.content
            if _PLACEHOLDER.match(content.strip()):
                sections.append(section)
                continue
            if section.section_type is ResumeSectionType.SKILLS:
                content = _skills_content(content, ctx, weights)
            elif section.section_type is ResumeSectionType.SUMMARY:
                content = _summary_content(content, ctx, weights)
            elif section.section_type is ResumeSectionType.EXPERIENCE:
                content = _reorder(content, weights, reorder_blocks=False)
            elif section.section_type is ResumeSectionType.PROJECTS:
                content = _reorder(content, weights, reorder_blocks=True)
            if self.settings.humanize and section.section_type in _PROSE_SECTIONS:
                content = self._cleanup_section(content, ctx)
            sections.append(section.model_copy(update={"content": content}))
        headline = _aligned_headline(document.headline, ctx)
        return document.model_copy(update={"sections": sections, "headline": headline})

    def _cleanup_section(self, content: str, ctx: "_Context") -> str:
        prose = {text for _, text, _ in prose_lines(f"## X\n{content}")}
        out = []
        for line in content.splitlines():
            bullet = line.startswith("- ")
            text = line[2:] if bullet else line
            if text.strip() in prose:
                cleaned = self._humanizer.cleanup(text)
                if cleaned and _subset(cleaned, text):
                    text = cleaned
            out.append(f"- {text}" if bullet else text)
        return "\n".join(out)

    # --- LLM round ----------------------------------------------------------

    async def _llm_round(
        self, version: _Version, ctx: "_Context", rejected: list[str]
    ) -> ResumeDocument:
        assert self._llm is not None
        report, human = version.ats, version.human
        flagged: dict[str, list[str]] = {}
        for flag in human.flags if human else []:
            flagged.setdefault(flag.line, []).append(flag.detail)
        wanted = list(report.missing_on_resume) + [
            k.keyword
            for k in report.keywords
            if k.kind == "hard"
            and 0 < k.resume_count < min(k.jd_count, 2)
            and ctx.facts.has(k.keyword)
        ]
        wanted_names = [ctx.facts.name_for(k) for k in wanted]
        budget = self.settings.max_bullet_rewrites_per_round
        full_name = version.document.full_name
        sections = []
        for section in version.document.sections:
            content = section.content
            if _PLACEHOLDER.match(content.strip()):
                sections.append(section)
                continue
            if section.section_type is ResumeSectionType.SUMMARY:
                issues = [d for line in content.splitlines() for d in flagged.get(line.strip(), [])]
                if report.breakdown.job_title < 100:
                    issues.append(
                        f"Does not mention the role '{report.job_title}'; use the candidate's "
                        "closest real title from the facts"
                    )
                content = await self._safe_rewrite(
                    content,
                    kind="summary",
                    scope=ctx.facts,
                    facts=ctx.facts_text(),
                    keywords=wanted_names,
                    issues=issues,
                    ctx=ctx,
                    full_name=full_name,
                    rejected=rejected,
                )
            elif section.section_type in (ResumeSectionType.EXPERIENCE, ResumeSectionType.PROJECTS):
                blocks = content.split("\n\n")
                new_blocks = []
                for block in blocks:
                    scope = ctx.scope_for(block, section.section_type)
                    missing_here = [
                        scope.name_for(k)
                        for k in wanted
                        if scope.has(k) and not count_phrase(block, k)
                    ]
                    lines = block.splitlines()
                    first_bullet_done = False
                    for i, line in enumerate(lines):
                        if not line.startswith("- ") or line.startswith("- **") or budget <= 0:
                            continue
                        text = line[2:].strip()
                        issues = flagged.get(text, [])
                        use_keywords = missing_here if not first_bullet_done else []
                        if not issues and not use_keywords:
                            continue
                        first_bullet_done = first_bullet_done or bool(use_keywords)
                        budget -= 1
                        new_text = await self._safe_rewrite(
                            text,
                            kind="bullet",
                            scope=scope,
                            facts=scope.corpus[:_FACTS_CHAR_LIMIT],
                            keywords=use_keywords,
                            issues=issues,
                            ctx=ctx,
                            full_name=full_name,
                            rejected=rejected,
                        )
                        lines[i] = f"- {new_text}"
                    new_blocks.append("\n".join(lines))
                content = "\n\n".join(new_blocks)
            sections.append(section.model_copy(update={"content": content}))
        return version.document.model_copy(update={"sections": sections})

    async def _safe_rewrite(
        self,
        text: str,
        *,
        kind: str,
        scope: ProfileFacts,
        facts: str,
        keywords: list[str],
        issues: list[str],
        ctx: "_Context",
        full_name: str,
        rejected: list[str],
    ) -> str:
        assert self._llm is not None
        try:
            candidate = await self._humanizer.rewrite(
                text,
                llm=self._llm,
                kind=kind,
                facts=facts,
                job_title=ctx.spec.title,
                keywords=keywords,
                issues=issues,
                full_name=full_name,
            )
        except Exception as exc:  # LLM failure never blocks tailoring
            logger.warning("LLM rewrite failed ({}); keeping the original wording.", exc)
            return text
        if candidate == text:
            return text
        problems = [p for p in scope.violations(candidate) if not _already_in(p, text)]
        if problems:
            rejected.append(f"{kind} rewrite rejected: {'; '.join(problems)}")
            return text
        return candidate


# --- helpers ------------------------------------------------------------------

_PROSE_SECTIONS = {
    ResumeSectionType.SUMMARY,
    ResumeSectionType.EXPERIENCE,
    ResumeSectionType.PROJECTS,
}


class _Context:
    def __init__(
        self, job: Job, spec: JobSpec, facts: ProfileFacts, profile: CareerProfile | None
    ) -> None:
        self.job = job
        self.spec = spec
        self.facts = facts
        self.profile = profile
        self._scopes: dict[str, ProfileFacts] = {}

    def facts_text(self) -> str:
        return self.facts.corpus[:_FACTS_CHAR_LIMIT]

    def scope_for(self, block: str, section_type: ResumeSectionType) -> ProfileFacts:
        """Facts for the single role or project a block describes."""
        heading = block.splitlines()[0] if block else ""
        if heading in self._scopes:
            return self._scopes[heading]
        scope: ProfileFacts | None = None
        lowered = heading.lower()
        if self.profile is not None:
            if section_type is ResumeSectionType.EXPERIENCE:
                exp = _match_experience(self.profile.experience, lowered)
                scope = ProfileFacts.for_experience(exp) if exp else None
            else:
                project = _match_project(self.profile.projects, lowered)
                scope = ProfileFacts.for_project(project) if project else None
        if scope is None:
            scope = ProfileFacts.from_text(block) if self.profile is None else self.facts
        self._scopes[heading] = scope
        return scope


def _match_experience(items: list[ExperienceProfile], heading: str) -> ExperienceProfile | None:
    for exp in items:
        if exp.company_name.lower() in heading and exp.title.lower() in heading:
            return exp
    return None


def _match_project(items: list[ProjectProfile], heading: str) -> ProjectProfile | None:
    for project in items:
        if heading.lstrip("# ").strip() == project.name.strip().lower():
            return project
    return None


def _facts_from_document(document: ResumeDocument) -> ProfileFacts:
    markdown = to_markdown(document)
    titles: list[str] = []
    if document.headline:
        titles.append(document.headline)
    experience = document.section(ResumeSectionType.EXPERIENCE)
    if experience:
        for line in experience.content.splitlines():
            if line.startswith("### "):
                titles.append(re.split(r"\s[—–-]\s", line[4:], maxsplit=1)[0].strip())
    skills: list[str] = []
    skills_section = document.section(ResumeSectionType.SKILLS)
    if skills_section:
        skills += _skill_items(skills_section.content)
    for line in markdown.splitlines():
        if line.startswith("**Technologies:**"):
            skills += [s.strip() for s in line.split(":**", 1)[1].split(",") if s.strip()]
    return ProfileFacts.from_text(markdown, titles, skills)


def _skill_items(content: str) -> list[str]:
    items: list[str] = []
    for line in content.splitlines():
        body = line[2:] if line.startswith("- ") else line
        if ":**" in body:
            body = body.split(":**", 1)[1]
        items += [s.strip().strip("*") for s in body.split(",") if s.strip().strip("*")]
    return items


def _skills_content(content: str, ctx: _Context, weights: dict[str, float]) -> str:
    """Rebuild Skills: profile skills grouped by category, job-relevant first,
    plus technologies the candidate used in a role or project that the job
    asks for but the skills list doesn't mention."""
    if ctx.profile is not None:
        listed = [(s.name, str(s.category)) for s in ctx.profile.skills]
    else:
        listed = [(name, "other") for name in _skill_items(content)]
    seen = {canonical(name) for name, _ in listed}
    for name in ctx.facts.skill_names:
        key = canonical(name)
        if key in weights and key not in seen:
            listed.append((name, "other"))
            seen.add(key)

    groups: dict[str, list[tuple[int, str, float]]] = {}
    added: set[str] = set()
    for index, (name, fallback) in enumerate(listed):
        key = canonical(name)
        if key in added:
            continue
        added.add(key)
        category = category_of(name)
        label = category_label(category) if category else fallback.replace("_", " ").title()
        groups.setdefault(label, []).append((index, name.strip(), weights.get(key, 0.0)))
    order = [category_label(c) for c in _CATEGORY_SEQUENCE]

    def group_key(label: str) -> tuple[float, int]:
        best = max(w for _, _, w in groups[label])
        return (-best, order.index(label) if label in order else len(order))

    lines = []
    for label in sorted(groups, key=group_key):
        items = sorted(groups[label], key=lambda item: (-item[2], item[0]))
        lines.append(f"- **{label}:** {', '.join(name for _, name, _ in items)}")
    return "\n".join(lines) if lines else content


_CATEGORY_SEQUENCE = [
    "programming_languages",
    "frameworks",
    "databases",
    "cloud",
    "devops",
    "ai_ml",
    "tools",
    "operating_systems",
    "soft_skills",
]


def best_title(ctx: _Context) -> str | None:
    """The candidate's own title (headline or a past role) closest to the job title."""
    target = set(core_title(ctx.spec.title).split())
    if not target:
        return None
    scored = []
    for index, title in enumerate(ctx.facts.titles):
        tokens = set(core_title(title).split())
        overlap = len(tokens & target)
        if overlap and "intern" not in title.lower():
            scored.append((overlap / len(target | tokens), -index, title.strip()))
    return max(scored)[2] if scored else None


def _aligned_headline(headline: str | None, ctx: _Context) -> str | None:
    title = best_title(ctx)
    if not title:
        return headline
    if headline and title_score(ctx.spec.title, headline) >= title_score(ctx.spec.title, title):
        return headline
    return title


def _summary_content(content: str, ctx: _Context, weights: dict[str, float]) -> str:
    summary = content.strip()
    top = [
        k
        for k, _ in sorted(weights.items(), key=lambda kv: -kv[1])
        if ctx.facts.has(k) and not count_phrase(summary, k)
    ][:5]
    names = [ctx.facts.name_for(k) for k in top]
    if not summary:
        title = best_title(ctx) or (ctx.facts.titles[0] if ctx.facts.titles else "Engineer")
        return f"{title} with hands-on experience in {_join(names)}." if names else title
    if names and "hands-on experience with" not in summary.lower():
        summary = f"{summary.rstrip()} Hands-on experience with {_join(names)}."
    return summary


def _join(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _relevance(text: str, weights: dict[str, float]) -> float:
    return sum(w for k, w in weights.items() if count_phrase(text, k))


def _reorder(content: str, weights: dict[str, float], reorder_blocks: bool) -> str:
    """Move bullets that match the job up inside each block; for projects,
    also move the most relevant projects first. Roles stay in date order."""
    blocks = content.split("\n\n")
    new_blocks = []
    for block in blocks:
        lines = block.splitlines()
        bullets = [
            (i, line)
            for i, line in enumerate(lines)
            if line.startswith("- ") and not line.startswith("- **")
        ]
        if len(bullets) > 1:
            ranked = sorted(bullets, key=lambda b: (-_relevance(b[1], weights), b[0]))
            for (slot, _), (_, line) in zip(bullets, ranked, strict=True):
                lines[slot] = line
        new_blocks.append("\n".join(lines))
    if reorder_blocks and all(b.startswith("### ") for b in new_blocks):
        indexed = list(enumerate(new_blocks))
        indexed.sort(key=lambda ib: (-_relevance(ib[1], weights), ib[0]))
        new_blocks = [b for _, b in indexed]
    return "\n\n".join(new_blocks)


def _subset(cleaned: str, original: str) -> bool:
    """True when cleanup only removed/replaced words (no new keywords or numbers)."""
    return set(find_keywords(cleaned)) <= set(find_keywords(original)) and set(
        _NUMBER.findall(cleaned)
    ) <= set(_NUMBER.findall(original))


def _already_in(problem: str, original: str) -> bool:
    """A 'violation' that the original text already contained isn't new."""
    match = re.search(r"'([^']+)'", problem)
    if not match:
        return False
    value = match.group(1)
    if problem.startswith("skill/tool"):
        return bool(count_phrase(original, value))
    return value.lower() in original.lower()


def _introduced_claims(original: str, final: str, facts: ProfileFacts) -> list[str]:
    """Keywords/numbers in `final` that are in neither the starting resume nor the facts."""
    before = set(find_keywords(original)) | facts.keywords
    problems = [f"skill '{k}'" for k in find_keywords(final) if k not in before]
    numbers_before = {n.replace(",", "") for n in _NUMBER.findall(original)} | facts.numbers
    problems += [
        f"number '{n}'" for n in _NUMBER.findall(final) if n.replace(",", "") not in numbers_before
    ]
    return list(dict.fromkeys(problems))
