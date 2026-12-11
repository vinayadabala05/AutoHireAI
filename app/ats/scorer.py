"""ATS match scoring, modelled on Jobscan-style checkers and real ATS parsers.

`AtsScorer.score()` compares a resume (Markdown/plain text or a
`ResumeDocument`, optionally with the HTML that gets printed to PDF) with a
job posting and returns an `AtsReport`: a 0-100 score, a per-category
breakdown (weights in `app.ats.models.CATEGORY_WEIGHTS`), matched and
missing keywords, and concrete fixes.

What is measured, and why:

- **Hard skills (45)**: tools, languages and platforms from the posting,
  found with the shared intelligence vocabulary plus extra spellings
  (`app.ats.keywords`). Required keywords weigh twice as much as
  nice-to-haves, and keywords the posting repeats weigh more. A keyword the
  posting mentions several times gets full credit only if the resume
  mentions it at least twice, as keyword-count checkers do.
- **Job title (10)**: recruiters search ATSs by title. Exact title on the
  resume scores 100; the title without its seniority words scores 85.
- **Soft skills (5)**, **education (5)**, **years of experience (5)**:
  stated requirements the posting makes.
- **Sections (10)**: standard headings (Summary, Experience, Skills,
  Education) that parsers use to split a resume into fields.
- **Parseability (15)**: single column, real text, no tables, images, text
  boxes or header/footer content, standard fonts, consistent date format,
  contact details in the body.
- **Length (5)**: roughly one to two pages of text.

Deterministic and offline: no LLM, no network.
"""

import re
from dataclasses import dataclass
from datetime import date

from app.ats.facts import DEGREE_NAMES, ProfileFacts, degree_levels
from app.ats.keywords import canonical, count_phrase, find_keywords, is_soft
from app.ats.models import AtsBreakdown, AtsReport, KeywordMatch
from app.career_profile.models import CareerProfile
from app.intelligence.models import JobPostingInput
from app.job_discovery.models import DiscoveredJob
from app.resume.formatter import to_markdown
from app.resume.models import ResumeDocument

JobLike = DiscoveredJob | JobPostingInput | str
ResumeLike = ResumeDocument | str

STANDARD_SECTIONS: dict[str, tuple[str, ...]] = {
    "Summary": ("summary", "professional summary", "profile", "career summary", "about me"),
    "Experience": (
        "experience",
        "work experience",
        "professional experience",
        "employment history",
        "work history",
    ),
    "Skills": ("skills", "technical skills", "core skills", "key skills", "skills & tools"),
    "Education": ("education", "education & training", "academic background"),
    "Projects": ("projects", "selected projects", "personal projects", "key projects"),
    "Certifications": ("certifications", "certificates", "licenses & certifications"),
}
REQUIRED_SECTIONS = ("Summary", "Experience", "Skills", "Education")

_LEVEL_WORDS = {
    "senior",
    "sr",
    "junior",
    "jr",
    "staff",
    "principal",
    "lead",
    "mid",
    "level",
    "entry",
    "i",
    "ii",
    "iii",
    "iv",
    "v",
    "1",
    "2",
    "3",
    "head",
    "chief",
    "associate",
    "intern",
}
_PREFERRED_MARKER = re.compile(
    r"nice[- ]to[- ]haves?|preferred|bonus(?: points)?|a plus|good[- ]to[- ]haves?|"
    r"would be great|pluses",
    re.IGNORECASE,
)
_SECTION_WORDS = re.compile(
    r"requirement|responsibilit|qualification|about|you'll|you will|we offer|benefits|"
    r"who you are|the role|must have",
    re.IGNORECASE,
)
_YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?years?", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for m in names
}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_FORMATS: dict[str, re.Pattern[str]] = {
    "Mon YYYY": re.compile(rf"\b(?:{_MONTH_RE})\.?\s+(?:19|20)\d{{2}}\b", re.IGNORECASE),
    "MM/YYYY": re.compile(r"\b(?:0?[1-9]|1[0-2])/(?:19|20)\d{2}\b"),
    "YYYY-MM": re.compile(r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])\b"),
}
_DATE_RANGE = re.compile(
    rf"\b({_MONTH_RE})\.?\s+((?:19|20)\d{{2}})\s*[–—-]+\s*"
    rf"(present|current|now|({_MONTH_RE})\.?\s+((?:19|20)\d{{2}}))",
    re.IGNORECASE,
)
_ODD_BULLETS = re.compile(r"^\s*[•◦▪●■►✓✔➤★]", re.MULTILINE)
_EMOJI = re.compile("[\U0001f300-\U0001faff☀-➿]")
_SAFE_FONTS = {
    "arial",
    "helvetica",
    "helvetica neue",
    "calibri",
    "cambria",
    "georgia",
    "garamond",
    "times new roman",
    "times",
    "segoe ui",
    "verdana",
    "tahoma",
    "trebuchet ms",
    "sans-serif",
    "serif",
    "roboto",
    "open sans",
    "lato",
    "book antiqua",
    "liberation sans",
    "dejavu sans",
    "system-ui",
    "-apple-system",
    "noto sans",
    "source sans pro",
    "carlito",
}


@dataclass
class JobSpec:
    """A job posting flattened into the parts the scorer reads."""

    title: str
    full_text: str
    required_text: str
    preferred_text: str
    listed_skills: list[str]

    @classmethod
    def from_job(cls, job: JobLike, title: str | None = None) -> "JobSpec":
        if isinstance(job, str):
            body, listed, explicit_preferred = job, [], ""
            job_title = title or ""
        elif isinstance(job, DiscoveredJob):
            body = "\n".join([job.description, *job.requirements])
            listed, explicit_preferred = list(job.skills), ""
            job_title = title or job.title
        else:
            body = "\n".join([job.description, *job.requirements, *job.responsibilities])
            listed, explicit_preferred = [], "\n".join(job.preferred_skills)
            job_title = title or job.title
        required, preferred = _split_preferred(body)
        preferred = "\n".join(p for p in (preferred, explicit_preferred) if p)
        full = "\n".join(p for p in (job_title, body, explicit_preferred, ", ".join(listed)) if p)
        return cls(job_title, full, "\n".join([job_title, required]), preferred, listed)


class AtsScorer:
    def score(
        self,
        resume: ResumeLike,
        job: JobLike,
        *,
        profile: CareerProfile | None = None,
        facts: ProfileFacts | None = None,
        html: str | None = None,
        job_title: str | None = None,
        today: date | None = None,
    ) -> AtsReport:
        """Score `resume` against `job`.

        `profile` (or precomputed `facts`) lets the report split missing
        keywords into "in your profile but not on the resume" and "not in
        your profile", and gives exact years of experience. `html` is the
        document that will be printed to PDF; when given, layout checks
        (tables, columns, fonts, header/footer) run on it too.
        """
        text = to_markdown(resume) if isinstance(resume, ResumeDocument) else resume
        spec = JobSpec.from_job(job, job_title)
        if facts is None and profile is not None:
            facts = ProfileFacts.from_profile(profile)

        keywords = self._keywords(spec, text, facts)
        hard = [k for k in keywords if k.kind == "hard"]
        soft = [k for k in keywords if k.kind == "soft"]

        sections = detect_sections(text)
        parse_issues, parse_penalty = parseability_issues(text, html)
        required_years = _required_years(spec.full_text)
        candidate_years = (
            profile_years(profile, today) if profile is not None else text_years(text, today)
        )
        required_degree = min(degree_levels(spec.full_text), default=None)
        candidate_degree = max(
            degree_levels(text) | (facts.degrees if facts else set()), default=None
        )
        words = word_count(text)

        breakdown = AtsBreakdown(
            hard_skills=_hard_score(hard),
            job_title=title_score(spec.title, text),
            soft_skills=(
                100.0 * sum(1 for k in soft if k.resume_count) / len(soft) if soft else 100.0
            ),
            education=_education_score(required_degree, candidate_degree, spec.full_text),
            experience_years=_years_score(required_years, candidate_years),
            sections=100.0 * sum(1 for s in REQUIRED_SECTIONS if s in sections) / 4,
            parseability=max(0.0, 100.0 - parse_penalty),
            length=_length_score(words),
        )
        for name in breakdown.weights:
            setattr(breakdown, name, round(getattr(breakdown, name), 1))

        missing = [k for k in hard if not k.resume_count]
        report = AtsReport(
            score=breakdown.total(),
            breakdown=breakdown,
            job_title=spec.title,
            keywords=keywords,
            matched_keywords=[k.keyword for k in keywords if k.resume_count],
            missing_keywords=[k.keyword for k in missing],
            missing_on_resume=[k.keyword for k in missing if k.in_profile],
            missing_from_profile=[k.keyword for k in missing if k.in_profile is False],
            missing_soft_skills=[k.keyword for k in soft if not k.resume_count],
            sections_found=sections,
            parse_issues=parse_issues,
            required_years=required_years,
            candidate_years=candidate_years,
            required_education=DEGREE_NAMES.get(required_degree) if required_degree else None,
            word_count=words,
        )
        report.fixes = _fixes(report, facts is not None)
        return report

    def _keywords(
        self, spec: JobSpec, resume_text: str, facts: ProfileFacts | None
    ) -> list[KeywordMatch]:
        jd_counts = find_keywords(spec.full_text)
        required_found = find_keywords(spec.required_text)
        preferred_found = find_keywords(spec.preferred_text) if spec.preferred_text else {}
        for skill in spec.listed_skills:
            key = canonical(skill)
            jd_counts[key] = max(jd_counts.get(key, 0), 1)
            # Providers extract `skills` from the whole posting, so a skill the
            # posting only lists as nice-to-have must stay preferred.
            if key in required_found or key not in preferred_found:
                required_found[key] = max(required_found.get(key, 0), 1)

        matches: list[KeywordMatch] = []
        for keyword, jd_count in jd_counts.items():
            soft = is_soft(keyword)
            importance = "required" if keyword in required_found else "preferred"
            base = (3.0 if importance == "required" else 1.5) * (0.5 if soft else 1.0)
            matches.append(
                KeywordMatch(
                    keyword=keyword,
                    kind="soft" if soft else "hard",
                    importance=importance,
                    jd_count=jd_count,
                    resume_count=count_phrase(resume_text, keyword),
                    weight=round(base * (1 + 0.25 * min(jd_count - 1, 4)), 2),
                    in_profile=facts.has(keyword) if facts is not None else None,
                )
            )
        matches.sort(key=lambda k: (-k.weight, k.keyword))
        return matches


# --- category scores -------------------------------------------------------


def _credit(match: KeywordMatch) -> float:
    if not match.resume_count:
        return 0.0
    return 1.0 if match.resume_count >= min(match.jd_count, 2) else 0.8


def _hard_score(hard: list[KeywordMatch]) -> float:
    total = sum(k.weight for k in hard)
    if not total:
        return 100.0
    return 100.0 * sum(k.weight * _credit(k) for k in hard) / total


def _title_tokens(title: str) -> list[str]:
    title = re.split(r"\s[-–—|(]|,|/|\(", title, maxsplit=1)[0]
    return [t for t in re.findall(r"[a-z0-9+#.]+", title.lower()) if t]


def core_title(title: str) -> str:
    """The role without seniority words or team suffix: "Senior Backend Engineer, Payments"
    -> "backend engineer"."""
    return " ".join(t for t in _title_tokens(title) if t not in _LEVEL_WORDS)


def title_score(title: str, text: str) -> float:
    if not title.strip():
        return 100.0
    lowered = " ".join(re.findall(r"[a-z0-9+#.]+", text.lower()))
    full = " ".join(_title_tokens(title))
    core = core_title(title)
    if full and re.search(rf"(?<![a-z0-9]){re.escape(full)}(?![a-z0-9])", lowered):
        return 100.0
    if core and re.search(rf"(?<![a-z0-9]){re.escape(core)}(?![a-z0-9])", lowered):
        return 85.0
    tokens = core.split()
    if not tokens:
        return 50.0
    present = sum(
        1 for t in tokens if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", lowered)
    )
    return 60.0 * present / len(tokens)


def _education_score(required: int | None, candidate: int | None, jd_text: str) -> float:
    if required is None:
        return 100.0
    if candidate is not None and candidate >= required:
        return 100.0
    floor = 60.0 if re.search(r"or equivalent|equivalent experience", jd_text, re.I) else 0.0
    return max(floor, 50.0 if candidate else 0.0)


def _required_years(text: str) -> float | None:
    values = [int(m.group(1)) for m in _YEARS.finditer(text) if 0 < int(m.group(1)) <= 15]
    return float(max(values)) if values else None


def _years_score(required: float | None, candidate: float | None) -> float:
    if required is None:
        return 100.0
    if candidate is None:
        return 50.0
    return min(1.0, candidate / required) * 100.0


def _length_score(words: int) -> float:
    if 350 <= words <= 1000:
        return 100.0
    if 250 <= words < 350 or 1000 < words <= 1300:
        return 75.0
    if 150 <= words < 250 or 1300 < words <= 1600:
        return 50.0
    return 25.0


# --- text helpers ------------------------------------------------------------


def _split_preferred(text: str) -> tuple[str, str]:
    """Split a posting into required text and nice-to-have text.

    A heading line ("Nice to have:", "Bonus points") switches to the
    preferred bucket until the next heading; a marker inside a longer line
    ("Kafka is a plus") moves the rest of that line only.
    """
    required: list[str] = []
    preferred: list[str] = []
    in_preferred = False
    for line in text.splitlines():
        bulleted = bool(re.match(r"\s*[-*•]", line))
        stripped = line.strip().lstrip("-*• ").strip()
        if not stripped:
            continue
        marker = _PREFERRED_MARKER.search(stripped)
        heading = stripped.endswith(":") or (
            not bulleted
            and len(stripped.split()) <= 4
            and bool(marker or _SECTION_WORDS.search(stripped))
        )
        if heading:
            in_preferred = bool(marker)
            (preferred if in_preferred else required).append(stripped)
        elif marker and not in_preferred:
            # "Experience with Kafka is a plus" / "Preferred: Go, Rust"
            before = stripped[: marker.start()]
            after = stripped[marker.end() :]
            if re.search(r"\w", after.split(".")[0]):
                required.append(before)
                preferred.append(after)
            else:
                preferred.append(before)
        else:
            (preferred if in_preferred else required).append(stripped)
    return "\n".join(required), "\n".join(preferred)


def detect_sections(text: str) -> list[str]:
    """Standard section names found as headings, in document order."""
    lookup = {alias: name for name, aliases in STANDARD_SECTIONS.items() for alias in aliases}
    found: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        heading = re.match(r"^#{1,3}\s+(.+)$", stripped)
        candidate = heading.group(1) if heading else stripped
        candidate = candidate.strip().rstrip(":").strip("*").strip().lower()
        if not heading and len(candidate.split()) > 4:
            continue
        name = lookup.get(candidate)
        if name and name not in found:
            found.append(name)
    return found


def parseability_issues(text: str, html: str | None = None) -> tuple[list[str], float]:
    issues: list[tuple[str, float]] = []
    body_text = _visible_body(html) if html else text
    if not _EMAIL.search(body_text):
        issues.append(
            (
                "No email address in the resume body; ATSs read contact details from "
                "the body, not page headers.",
                25,
            )
        )
    if not _PHONE.search(body_text):
        issues.append(("No phone number found.", 5))
    if len(re.findall(r"^\s*\|.*\|\s*$", text, re.MULTILINE)) >= 2:
        issues.append(("Content is laid out as a table; many parsers scramble tables.", 20))
    if "![" in text:
        issues.append(("Images in the resume; text inside images can't be read.", 15))
    if _ODD_BULLETS.search(text):
        issues.append(("Non-standard bullet symbols; use plain '-' bullets.", 5))
    if _EMOJI.search(text):
        issues.append(("Emoji or decorative symbols; parsers may drop or garble them.", 5))
    formats = [name for name, pattern in _DATE_FORMATS.items() if pattern.search(text)]
    if len(formats) > 1:
        issues.append((f"Dates use more than one format ({', '.join(formats)}).", 10))
    if html:
        issues += _html_issues(html)
    return [message for message, _ in issues], float(sum(points for _, points in issues))


def _html_issues(html: str) -> list[tuple[str, float]]:
    lowered = html.lower()
    issues: list[tuple[str, float]] = []
    if "<table" in lowered:
        issues.append(("HTML layout uses tables.", 20))
    if re.search(r"<(img|svg|canvas)\b", lowered):
        issues.append(("HTML contains images or graphics.", 15))
    if re.search(
        r"column-count|columns\s*:|display\s*:\s*(grid|flex)|float\s*:\s*(left|right)", lowered
    ):
        issues.append(("Multi-column layout (CSS columns/grid/flex/float).", 20))
    if re.search(r"<(header|footer)\b|position\s*:\s*fixed|@(top|bottom)-", lowered):
        issues.append(("Content placed in a page header/footer; parsers often skip it.", 15))
    if re.search(r"position\s*:\s*absolute|<textarea\b", lowered):
        issues.append(("Absolutely positioned text boxes.", 15))
    odd = [
        family
        for decl in re.findall(r"font-family\s*:\s*([^;}\n]+)", lowered)
        for family in (f.strip().strip("'\"") for f in decl.split(","))
        if family and family not in _SAFE_FONTS
    ]
    if odd:
        issues.append((f"Non-standard fonts: {', '.join(sorted(set(odd)))}.", 5))
    return issues


def _visible_body(html: str) -> str:
    body = re.sub(r"(?is)<(head|style|script|header|footer)\b.*?</\1>", " ", html)
    return re.sub(r"<[^>]+>", " ", body)


def word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9][\w'+#./-]*", text))


def profile_years(profile: CareerProfile, today: date | None = None) -> float:
    today = today or date.today()
    spans = [
        (exp.start_date, today if exp.is_current else (exp.end_date or today))
        for exp in profile.experience
        if "intern" not in exp.title.lower()
    ]
    return _merged_years(spans)


def text_years(text: str, today: date | None = None) -> float | None:
    today = today or date.today()
    experience = _section_text(text, "Experience")
    spans: list[tuple[date, date]] = []
    for m in _DATE_RANGE.finditer(experience):
        start = date(int(m.group(2)), _MONTHS[m.group(1).lower()], 1)
        end = date(int(m.group(5)), _MONTHS[m.group(4).lower()], 1) if m.group(4) else today
        spans.append((start, end))
    return _merged_years(spans) if spans else None


def _merged_years(spans: list[tuple[date, date]]) -> float:
    total = 0
    current: tuple[date, date] | None = None
    for start, end in sorted(s for s in spans if s[1] >= s[0]):
        if current and start <= current[1]:
            current = (current[0], max(current[1], end))
            continue
        if current:
            total += (current[1] - current[0]).days
        current = (start, end)
    if current:
        total += (current[1] - current[0]).days
    return round(total / 365.25, 1)


def _section_text(text: str, name: str) -> str:
    aliases = STANDARD_SECTIONS[name]
    out: list[str] = []
    inside = False
    for line in text.splitlines():
        heading = re.match(r"^#{1,2}\s+(.+)$", line.strip())
        if heading:
            inside = heading.group(1).strip().lower() in aliases
            continue
        if inside:
            out.append(line)
    return "\n".join(out) if out else text


# --- fixes ------------------------------------------------------------------


def _fixes(report: AtsReport, has_profile: bool) -> list[str]:
    fixes: list[str] = []
    by_name = {k.keyword: k for k in report.keywords}
    for keyword in report.missing_on_resume:
        fixes.append(
            f"Add '{keyword}' to Skills or to a bullet where you used it; "
            "it is in your profile but not on this resume."
        )
    for keyword in report.missing_from_profile:
        level = by_name[keyword].importance
        fixes.append(
            f"The job lists '{keyword}' ({level}) and it is not in your profile. "
            "Add it only if you have real experience with it."
        )
    if not has_profile and report.missing_keywords:
        fixes.append(
            "Missing keywords: "
            + ", ".join(report.missing_keywords)
            + ". Score with a profile to see which of these you already have."
        )
    for k in report.keywords:
        if k.kind == "hard" and 0 < k.resume_count < min(k.jd_count, 2):
            fixes.append(
                f"'{k.keyword}' appears {k.jd_count} times in the posting but once on the "
                "resume; mention it again where you actually used it."
            )
    if report.breakdown.job_title < 100 and report.job_title:
        fixes.append(
            f"Use the posting's title '{report.job_title}' (or your closest real title) in "
            "your headline or summary."
        )
    for section in REQUIRED_SECTIONS:
        if section not in report.sections_found:
            fixes.append(f"Add a section with the standard heading '{section}'.")
    fixes += report.parse_issues
    if report.word_count < 350:
        fixes.append(f"Resume is short ({report.word_count} words); aim for 350-1000.")
    elif report.word_count > 1000:
        fixes.append(f"Resume is long ({report.word_count} words); aim for 350-1000.")
    if report.missing_soft_skills:
        fixes.append(
            "Soft skills the posting mentions: "
            + ", ".join(report.missing_soft_skills)
            + ". Show them in a bullet only where it is true."
        )
    if (
        report.required_years
        and report.candidate_years is not None
        and report.candidate_years < report.required_years
    ):
        fixes.append(
            f"The posting asks for {report.required_years:g}+ years; the resume shows about "
            f"{report.candidate_years:g}. This can't be fixed by wording."
        )
    if report.breakdown.education < 100 and report.required_education:
        fixes.append(f"The posting asks for a {report.required_education} degree.")
    return fixes
