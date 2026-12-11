"""Natural-writing checks for resume text.

Generated resumes tend to share the same tells: stock phrases
("spearheaded", "leveraged", "results-driven", "in today's fast-paced"),
em-dashes everywhere, every bullet opening with the same word, bullets of
identical length and shape, and piles of adjectives. Recruiters notice
these and they make a resume read as boilerplate.

`Humanizer` does three things:

- `check()`: deterministic checks over the prose lines of a resume
  (summary, bullets, descriptions), returning a `HumanReport` with flagged
  lines and a 0-100 naturalness score.
- `cleanup()`: deterministic, meaning-preserving edits (plain verbs for
  stock verbs, dropping filler words and phrases, commas for em-dashes in
  prose). It never adds information.
- `rewrite()`: an LLM rewrite (`prompts/resume/natural_rewrite.txt`) asking
  for plain, specific, varied wording grounded only in the given facts. The
  caller (`ResumeTailor`) checks the result against the candidate's profile
  before using it.

These are writing-quality checks, nothing more: they don't try to hide
anything from detectors and use no tricks such as invisible characters or
look-alike letters.
"""

import re
import statistics

from app.ats.models import HumanFlag, HumanReport
from app.llm.models import LLMRequest
from app.llm.service import LLMService

# phrase regex -> plain replacement (None = flag only; the LLM rewrite handles it)
AI_PHRASES: dict[str, str | None] = {
    r"spearhead(?:ed)?": "led",
    r"spearheading": "leading",
    r"leveraged": "used",
    r"leveraging": "using",
    r"leverages?": "use",
    r"utilized": "used",
    r"utilizing": "using",
    r"utiliz(?:e|es)": "use",
    r"harnessed": "used",
    r"harnessing": "using",
    r"delve(?:d|s)? into": "looked into",
    r"delving into": "looking into",
    r"seamlessly": "",
    r"seamless": "smooth",
    r"robust": "reliable",
    r"cutting[- ]edge": "modern",
    r"state[- ]of[- ]the[- ]art": "modern",
    r"results[- ]driven": "",
    r"results[- ]oriented": "",
    r"highly motivated": "",
    r"proven track record of": "track record of",
    r"passionate about": "focused on",
    r"in today'?s fast[- ]paced (?:world|environment|landscape|market),? ?": "",
    r"meticulously": "carefully",
    r"meticulous": "careful",
    r"showcasing": "showing",
    r"plethora of": "many",
    r"myriad(?: of)?": "many",
    r"a wide (?:range|array|variety) of": "many",
    r"dynamic": None,
    r"passionate": None,
    r"synerg(?:y|ies|ize|istic)": None,
    r"(?:a )?testament to": None,
    r"fast[- ]paced": None,
    r"innovative": None,
    r"game[- ]chang(?:er|ing)": None,
    r"world[- ]class": None,
    r"best[- ]in[- ]class": None,
    r"orchestrated": None,
    r"championed": None,
    r"fostered": None,
    r"empower(?:ed|ing)?": None,
    r"elevat(?:e|ed|ing)": None,
    r"pivotal": None,
    r"unwavering": None,
    r"tapestry": None,
    r"realm": None,
    r"landscape": None,
    r"navigat(?:e|ed|ing) the complexit(?:y|ies)": None,
    r"commitment to excellence": None,
    r"think(?:ing)? outside the box": None,
    r"go[- ]getter": None,
    r"underscor(?:e|es|ed|ing)": None,
    r"thrives? in": None,
    r"self[- ]starter": None,
    r"detail[- ]oriented": None,
}
# Plain list for the rewrite prompt.
AVOID_WORDS = [
    "spearheaded",
    "leveraged",
    "utilized",
    "harnessed",
    "delve",
    "seamless(ly)",
    "robust",
    "cutting-edge",
    "state-of-the-art",
    "dynamic",
    "results-driven",
    "passionate",
    "synergy",
    "in today's fast-paced world",
    "testament to",
    "innovative",
    "world-class",
    "orchestrated",
    "championed",
    "fostered",
    "empowered",
    "elevated",
    "pivotal",
    "tapestry",
    "realm",
    "landscape",
    "underscore",
    "proven track record",
    "go-getter",
    "self-starter",
]
_PHRASE_PATTERNS = [
    (re.compile(rf"(?<![A-Za-z]){p}(?![A-Za-z])", re.IGNORECASE), p, r)
    for p, r in AI_PHRASES.items()
]
ADJECTIVES = {
    "innovative",
    "dynamic",
    "robust",
    "comprehensive",
    "strategic",
    "exceptional",
    "extensive",
    "seamless",
    "impactful",
    "proven",
    "diverse",
    "critical",
    "significant",
    "outstanding",
    "cutting-edge",
    "world-class",
    "passionate",
    "highly",
    "key",
    "complex",
    "scalable",
    "efficient",
    "effective",
    "successful",
    "strong",
    "excellent",
    "various",
    "multiple",
    "high-quality",
    "advanced",
    "creative",
    "unique",
    "versatile",
}
_FORMULAIC = re.compile(
    r",\s*(resulting in|leading to|enabling|ensuring|driving)\b|\bby \d+(\.\d+)?%", re.IGNORECASE
)
_DATE_LINE = re.compile(r"\b(19|20)\d{2}\b.*(–|-|Present)|(Present|Current)\b", re.IGNORECASE)
_SKIP_SECTIONS = {"skills", "education", "certificates", "certifications"}

_PENALTY = {
    "ai_phrase": 4.0,
    "em_dash": 5.0,
    "repeated_opening": 6.0,
    "uniform_length": 8.0,
    "formulaic_structure": 8.0,
    "adjectives": 3.0,
}
_CAPS = {"ai_phrase": 40.0, "repeated_opening": 18.0, "adjectives": 15.0, "em_dash": 10.0}


def prose_lines(markdown: str) -> list[tuple[int, str, bool]]:
    """(line number, text without bullet, is_bullet) for every prose line.

    Headings, the contact/headline block, date lines, "**Label:**" lines and
    the Skills/Education/Certificates sections are not prose and are skipped.
    """
    out: list[tuple[int, str, bool]] = []
    section = ""
    for number, raw in enumerate(markdown.splitlines(), start=1):
        line = raw.strip()
        if line.startswith("## "):
            section = line[3:].strip().lower()
            continue
        if not line or line.startswith("#") or not section or section in _SKIP_SECTIONS:
            continue
        bullet = line.startswith("- ")
        text = line[2:].strip() if bullet else line
        if text.startswith("**") or text.startswith("_"):
            continue
        if not bullet and _DATE_LINE.search(text) and len(text.split()) < 12:
            continue
        out.append((number, text, bullet))
    return out


class Humanizer:
    def check(self, markdown: str) -> HumanReport:
        lines = prose_lines(markdown)
        flags: list[HumanFlag] = []
        hits: dict[str, int] = {}

        for number, text, _ in lines:
            for pattern, _name, _replacement in _PHRASE_PATTERNS:
                for match in pattern.finditer(text):
                    phrase = match.group(0).strip().lower()
                    hits[phrase] = hits.get(phrase, 0) + 1
                    flags.append(
                        HumanFlag(
                            line_number=number,
                            line=text,
                            kind="ai_phrase",
                            detail=f"Overused phrase '{phrase}'.",
                        )
                    )
            adjectives = [w for w in re.findall(r"[a-z\-]+", text.lower()) if w in ADJECTIVES]
            if len(adjectives) >= 3:
                flags.append(
                    HumanFlag(
                        line_number=number,
                        line=text,
                        kind="adjectives",
                        detail=f"Many adjectives ({', '.join(adjectives)}); say what was done.",
                    )
                )

        dash_lines = [(n, t) for n, t, _ in lines if "—" in t]
        total_dashes = sum(t.count("—") for _, t in dash_lines)
        if total_dashes > 2 or any(t.count("—") > 1 for _, t in dash_lines):
            for number, text in dash_lines:
                flags.append(
                    HumanFlag(
                        line_number=number,
                        line=text,
                        kind="em_dash",
                        detail=f"Em-dash overuse ({total_dashes} in prose).",
                    )
                )

        bullets = [(n, t) for n, t, is_bullet in lines if is_bullet]
        flags += self._bullet_pattern_flags(bullets)

        penalty_by_kind: dict[str, float] = {}
        for flag in flags:
            penalty_by_kind[flag.kind] = penalty_by_kind.get(flag.kind, 0.0) + _PENALTY[flag.kind]
        if any(f.kind == "em_dash" for f in flags):
            penalty_by_kind["em_dash"] = _PENALTY["em_dash"] * min(2, total_dashes // 2 or 1)
        for kind in ("uniform_length", "formulaic_structure"):
            if kind in penalty_by_kind:
                penalty_by_kind[kind] = _PENALTY[kind]
        penalty = sum(min(v, _CAPS.get(k, v)) for k, v in penalty_by_kind.items())
        return HumanReport(
            score=round(max(0.0, 100.0 - penalty), 1),
            flags=flags,
            phrase_hits=hits,
            prose_lines=len(lines),
        )

    def _bullet_pattern_flags(self, bullets: list[tuple[int, str]]) -> list[HumanFlag]:
        flags: list[HumanFlag] = []
        if len(bullets) < 3:
            return flags
        openings: dict[str, list[tuple[int, str]]] = {}
        for number, text in bullets:
            first = re.sub(r"[^a-z]", "", text.split()[0].lower()) if text.split() else ""
            openings.setdefault(first, []).append((number, text))
        limit = max(2, int(len(bullets) * 0.4))
        for word, group in openings.items():
            if word and len(group) > limit:
                for number, text in group[limit:]:
                    flags.append(
                        HumanFlag(
                            line_number=number,
                            line=text,
                            kind="repeated_opening",
                            detail=f"{len(group)} bullets start with '{word}'.",
                        )
                    )
        if len(bullets) >= 5:
            lengths = [len(t.split()) for _, t in bullets]
            mean = statistics.mean(lengths)
            if mean and statistics.pstdev(lengths) / mean < 0.15:
                flags.append(
                    HumanFlag(
                        line_number=bullets[0][0],
                        line=bullets[0][1],
                        kind="uniform_length",
                        detail="Bullets are all about the same length; vary them.",
                    )
                )
            formulaic = [b for b in bullets if _FORMULAIC.search(b[1])]
            if len(formulaic) >= 0.7 * len(bullets):
                flags.append(
                    HumanFlag(
                        line_number=formulaic[0][0],
                        line=formulaic[0][1],
                        kind="formulaic_structure",
                        detail="Most bullets follow the same 'did X, resulting in Y%' template.",
                    )
                )
        return flags

    def cleanup(self, text: str) -> str:
        """Meaning-preserving edits to one prose line or paragraph."""
        result = text
        for pattern, _name, replacement in _PHRASE_PATTERNS:
            if replacement is None:
                continue
            result = pattern.sub(lambda m, r=replacement: _match_case(m.group(0), r), result)
        result = re.sub(r"\s*—\s*", ", ", result)
        result = re.sub(r"\s{2,}", " ", result)
        result = re.sub(r"\s+([,.;:])", r"\1", result)
        result = re.sub(r",\s*,", ",", result)
        result = re.sub(r"\ban ([bcdfghjklmnpqrstvwxz])", r"a \1", result)
        result = result.strip()
        if result and text[:1].isupper():
            result = result[0].upper() + result[1:]
        return result

    async def rewrite(
        self,
        text: str,
        *,
        llm: LLMService,
        kind: str,
        facts: str,
        job_title: str,
        keywords: list[str],
        issues: list[str],
        full_name: str = "the candidate",
    ) -> str:
        """Ask the LLM for a plainer version of `text`. Returns `text` on any doubt."""
        prompt = llm.render_prompt(
            "resume",
            "natural_rewrite",
            {
                "full_name": full_name,
                "kind": kind,
                "job_title": job_title or "the target role",
                "original_text": text,
                "facts": facts,
                "keywords": ", ".join(keywords) if keywords else "none",
                "issues": "; ".join(issues) if issues else "none",
                "avoid_words": ", ".join(AVOID_WORDS),
            },
        )
        response = await llm.generate(LLMRequest(prompt=prompt, temperature=0.5))
        candidate = response.content.strip().strip('"').strip()
        if kind == "bullet":
            candidate = candidate.lstrip("-•* ").strip()
            if "\n" in candidate:
                return text
        if not candidate or len(candidate) > 2 * len(text) + 200:
            return text
        return candidate


def _match_case(original: str, replacement: str) -> str:
    if replacement and original[:1].isupper():
        return replacement[0].upper() + replacement[1:]
    return replacement
