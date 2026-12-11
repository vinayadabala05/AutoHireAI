"""What the candidate can honestly claim, and a guard that enforces it.

`ProfileFacts` is built from a `CareerProfile` (or, when no profile is at
hand, from a resume that was itself generated from one). The tailor checks
every piece of rewritten text with `ProfileFacts.violations()` before
accepting it: a rewrite that mentions a skill, tool, number, date, degree
or proper noun (employer, product, title word) not found in the facts is
thrown away and the previous wording is kept. The guard is deliberately
strict; a false rejection only costs a rewrite, a false acceptance would put
an untrue claim on someone's resume.
"""

import re
from dataclasses import dataclass, field

from app.ats.keywords import canonical, find_keywords
from app.career_profile.models import CareerProfile, ExperienceProfile, ProjectProfile

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9&+#.\-']*[A-Za-z0-9+#]|[A-Za-z]")
_PROPER = re.compile(r"(?<![\w.])[A-Z][A-Za-z0-9&+#.\-']*[A-Za-z0-9+#]")
_SENTENCE_START = re.compile(r"(?:^|[.!?:;]\s+|\n\s*|^-\s+|\(\s*)$")

DEGREE_PATTERNS: dict[int, re.Pattern[str]] = {
    4: re.compile(r"(?<![A-Za-z])(ph\.?\s?d\.?|doctorate|doctor of)(?![A-Za-z])", re.IGNORECASE),
    3: re.compile(
        r"(?<![A-Za-z])(master'?s?|m\.\s?s\.?|msc|m\.sc\.?|mba|m\.?eng\.?|m\.?tech)(?![A-Za-z])",
        re.IGNORECASE,
    ),
    2: re.compile(
        r"(?<![A-Za-z])(bachelor'?s?|b\.\s?s\.?|bs|bsc|b\.sc\.?|b\.\s?a\.|b\.?tech|b\.e\.|"
        r"b\.?eng\.?|undergraduate degree)(?![A-Za-z])",
        re.IGNORECASE,
    ),
    1: re.compile(r"(?<![A-Za-z])associate'?s?\s+degree(?![A-Za-z])", re.IGNORECASE),
}
DEGREE_NAMES = {4: "PhD", 3: "Master's", 2: "Bachelor's", 1: "Associate's"}

# Capitalised words that carry no factual claim on their own.
_COMMON_PROPER = {
    "i",
    "a",
    "an",
    "the",
    "api",
    "apis",
    "ui",
    "ux",
    "qa",
    "saas",
    "b2b",
    "b2c",
    "mvp",
    "kpi",
    "kpis",
    "sla",
    "slas",
    "pr",
    "prs",
    "okrs",
    "it",
    "ai",
    "llms",
    "and",
    "or",
    "with",
    "for",
    "in",
    "on",
    "to",
    "of",
    "by",
    "as",
    "at",
    "from",
    "end",
    "q1",
    "q2",
    "q3",
    "q4",
    "led",
    "built",
    "worked",
    "designed",
    "developed",
    "reduced",
    "cut",
}


# Ordinary words that often open a resume sentence. A capitalised sentence
# opener outside this list (and outside the profile) is treated as a name.
_STARTERS = {
    "about",
    "across",
    "after",
    "along",
    "also",
    "as",
    "before",
    "began",
    "brought",
    "built",
    "by",
    "comfortable",
    "currently",
    "cut",
    "drove",
    "during",
    "each",
    "engineer",
    "every",
    "focused",
    "for",
    "from",
    "full",
    "gave",
    "grew",
    "hands",
    "held",
    "helped",
    "here",
    "in",
    "into",
    "kept",
    "known",
    "made",
    "most",
    "my",
    "now",
    "on",
    "over",
    "owned",
    "ran",
    "recent",
    "recently",
    "rewrote",
    "set",
    "shipped",
    "since",
    "skilled",
    "software",
    "strong",
    "the",
    "these",
    "this",
    "through",
    "to",
    "took",
    "under",
    "using",
    "when",
    "while",
    "with",
    "within",
    "won",
    "work",
    "worked",
    "wrote",
    "years",
}


def _ordinary_starter(word: str) -> bool:
    lower = word.lower()
    return lower in _STARTERS or lower.endswith(("ed", "ing"))


def degree_levels(text: str) -> set[int]:
    return {level for level, pattern in DEGREE_PATTERNS.items() if pattern.search(text)}


@dataclass
class ProfileFacts:
    corpus: str
    keywords: set[str] = field(default_factory=set)
    display: dict[str, str] = field(default_factory=dict)
    """canonical keyword -> the spelling the candidate uses."""
    numbers: set[str] = field(default_factory=set)
    words: set[str] = field(default_factory=set)
    degrees: set[int] = field(default_factory=set)
    titles: list[str] = field(default_factory=list)
    skill_names: list[str] = field(default_factory=list)
    """Explicitly listed skills first, then technologies used in roles/projects."""

    @classmethod
    def from_text(
        cls, text: str, titles: list[str] | None = None, skill_names: list[str] | None = None
    ) -> "ProfileFacts":
        keywords = set(find_keywords(text))
        display: dict[str, str] = {}
        for name in skill_names or []:
            key = canonical(name)
            keywords.add(key)
            display.setdefault(key, name.strip())
        return cls(
            corpus=text,
            keywords=keywords,
            display=display,
            numbers={n.replace(",", "") for n in _NUMBER.findall(text)},
            words={w.lower().strip(".'-") for w in _WORD.findall(text)},
            degrees=degree_levels(text),
            titles=list(titles or []),
            skill_names=list(dict.fromkeys(n.strip() for n in skill_names or [] if n.strip())),
        )

    @classmethod
    def from_profile(cls, profile: CareerProfile) -> "ProfileFacts":
        info = profile.personal_info
        parts: list[str] = [info.full_name, info.headline or "", info.summary or ""]
        parts += [info.location or ""]
        for exp in profile.experience:
            parts.append(_experience_text(exp))
        for project in profile.projects:
            parts.append(_project_text(project))
        for edu in profile.education:
            parts += [edu.degree, edu.field_of_study or "", edu.institution, edu.description or ""]
            parts += [str(d.year) for d in (edu.start_date, edu.end_date) if d]
        for cert in profile.certificates:
            parts += [cert.name, cert.issuing_organization]
        parts += [skill.name for skill in profile.skills]
        titles = [exp.title for exp in profile.experience]
        if info.headline:
            titles.insert(0, info.headline)
        skill_names = [skill.name for skill in profile.skills]
        for exp in profile.experience:
            skill_names += exp.technologies
        for project in profile.projects:
            skill_names += project.technologies
        return cls.from_text("\n".join(p for p in parts if p), titles, skill_names)

    @classmethod
    def for_experience(cls, exp: ExperienceProfile) -> "ProfileFacts":
        return cls.from_text(_experience_text(exp), [exp.title], list(exp.technologies))

    @classmethod
    def for_project(cls, project: ProjectProfile) -> "ProfileFacts":
        return cls.from_text(_project_text(project), [], list(project.technologies))

    def has(self, keyword: str) -> bool:
        return canonical(keyword) in self.keywords

    def name_for(self, keyword: str) -> str:
        key = canonical(keyword)
        return self.display.get(key, key)

    def violations(self, text: str) -> list[str]:
        """Every claim in `text` that these facts don't support (empty = safe)."""
        problems: list[str] = []
        for keyword in find_keywords(text):
            if keyword not in self.keywords:
                problems.append(f"skill/tool '{keyword}' is not in the profile")
        for number in _NUMBER.findall(text):
            if number.replace(",", "") not in self.numbers:
                problems.append(f"number '{number}' is not in the profile")
        for level in degree_levels(text) - self.degrees:
            problems.append(f"degree '{DEGREE_NAMES[level]}' is not in the profile")
        for match in _PROPER.finditer(text):
            word = match.group(0).strip(".'-")
            if word.lower() in self.words or word.lower() in _COMMON_PROPER:
                continue
            if _SENTENCE_START.search(text[: match.start()]) and _ordinary_starter(word):
                continue
            problems.append(f"name '{word}' is not in the profile")
        return list(dict.fromkeys(problems))


def _experience_text(exp: ExperienceProfile) -> str:
    dates = [str(d.year) for d in (exp.start_date, exp.end_date) if d]
    return "\n".join(
        [
            exp.title,
            exp.company_name,
            exp.location or "",
            exp.description or "",
            *exp.achievements,
            ", ".join(exp.technologies),
            *dates,
        ]
    )


def _project_text(project: ProjectProfile) -> str:
    return "\n".join(
        [
            project.name,
            project.description or "",
            *project.achievements,
            ", ".join(project.technologies),
        ]
    )
