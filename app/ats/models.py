"""Pydantic models for ATS scoring, natural-writing checks and tailoring.

`AtsSettings` is the autopilot config section (`ats:` in `autohire.yaml`).
Every report model here is plain data so it can be written to
`ats_report.json` with `model_dump(mode="json")` and served by the API as is.
"""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from app.resume.models import ResumeDocument

__all__ = [
    "AtsBreakdown",
    "AtsReport",
    "AtsSettings",
    "HumanFlag",
    "HumanReport",
    "KeywordMatch",
    "TailorResult",
]


class AtsSettings(BaseModel):
    """How hard the autopilot tries to tailor each resume.

    `target_score` is the ATS match score (0-100) to aim for. `max_rounds`
    caps the LLM revise-and-rescore rounds after the deterministic pass.
    `humanize` turns the natural-writing checks and cleanup on, and
    `min_naturalness` is the naturalness score (0-100) a version needs
    before it counts as meeting the target.
    """

    enabled: bool = True
    target_score: float = Field(default=90.0, ge=0.0, le=100.0)
    max_rounds: int = Field(default=3, ge=0, le=10)
    humanize: bool = True
    min_naturalness: float = Field(default=70.0, ge=0.0, le=100.0)
    max_bullet_rewrites_per_round: int = Field(default=8, ge=0)


# Category weights, in points out of 100. Kept next to the breakdown so the
# report and the docs can never disagree about how the total is formed.
CATEGORY_WEIGHTS: dict[str, float] = {
    "hard_skills": 45.0,
    "job_title": 10.0,
    "soft_skills": 5.0,
    "education": 5.0,
    "experience_years": 5.0,
    "sections": 10.0,
    "parseability": 15.0,
    "length": 5.0,
}


class AtsBreakdown(BaseModel):
    """Per-category scores, each 0-100 before weighting (see `CATEGORY_WEIGHTS`)."""

    hard_skills: float = 0.0
    job_title: float = 0.0
    soft_skills: float = 0.0
    education: float = 0.0
    experience_years: float = 0.0
    sections: float = 0.0
    parseability: float = 0.0
    length: float = 0.0
    weights: dict[str, float] = Field(default_factory=lambda: dict(CATEGORY_WEIGHTS))

    def total(self) -> float:
        points = sum(getattr(self, name) * weight / 100.0 for name, weight in self.weights.items())
        return round(points * 100.0 / sum(self.weights.values()), 1)


class KeywordMatch(BaseModel):
    """One keyword the job description asks for, and how the resume covers it."""

    keyword: str
    kind: str = "hard"
    """`"hard"` (tools, languages, platforms) or `"soft"`."""
    importance: str = "required"
    """`"required"` or `"preferred"`."""
    jd_count: int = 1
    resume_count: int = 0
    weight: float = 1.0
    in_profile: bool | None = None
    """True/False when a profile was given; None when scored from text only."""


class AtsReport(BaseModel):
    score: float = Field(ge=0.0, le=100.0)
    breakdown: AtsBreakdown
    job_title: str = ""
    keywords: list[KeywordMatch] = Field(default_factory=list)
    matched_keywords: list[str] = Field(default_factory=list)
    missing_keywords: list[str] = Field(default_factory=list)
    """Every hard-skill keyword from the posting that the resume lacks."""
    missing_on_resume: list[str] = Field(default_factory=list)
    """In the candidate's profile but not on this resume: fixable honestly."""
    missing_from_profile: list[str] = Field(default_factory=list)
    """Not in the candidate's profile at all: never added by the tailor."""
    missing_soft_skills: list[str] = Field(default_factory=list)
    sections_found: list[str] = Field(default_factory=list)
    parse_issues: list[str] = Field(default_factory=list)
    required_years: float | None = None
    candidate_years: float | None = None
    required_education: str | None = None
    word_count: int = 0
    fixes: list[str] = Field(default_factory=list)


class HumanFlag(BaseModel):
    line_number: int
    line: str
    kind: str
    """`ai_phrase`, `em_dash`, `repeated_opening`, `uniform_length`,
    `formulaic_structure` or `adjectives`."""
    detail: str


class HumanReport(BaseModel):
    score: float = Field(ge=0.0, le=100.0)
    """Naturalness, 0-100: 100 means none of the checks found anything."""
    flags: list[HumanFlag] = Field(default_factory=list)
    phrase_hits: dict[str, int] = Field(default_factory=dict)
    prose_lines: int = 0

    def flagged_lines(self) -> set[str]:
        return {flag.line for flag in self.flags}


class TailorResult(BaseModel):
    """The best resume version the tailor found, with its reports."""

    document: ResumeDocument
    markdown: str
    ats: AtsReport
    human: HumanReport | None = None
    target_score: float
    target_met: bool
    reason: str = ""
    rounds: int = 0
    score_history: list[float] = Field(default_factory=list)
    rejected_rewrites: list[str] = Field(default_factory=list)
    """Why LLM rewrites were discarded (e.g. they introduced an unknown skill)."""
    used_llm: bool = False
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def summary(self) -> dict[str, Any]:
        """The `ats_report.json` payload."""
        return {
            "score": self.ats.score,
            "target_score": self.target_score,
            "target_met": self.target_met,
            "reason": self.reason,
            "breakdown": self.ats.breakdown.model_dump(),
            "matched_keywords": self.ats.matched_keywords,
            "missing_keywords": {
                "on_profile_not_on_resume": self.ats.missing_on_resume,
                "not_in_profile": self.ats.missing_from_profile,
                "soft_skills": self.ats.missing_soft_skills,
                "all": self.ats.missing_keywords,
            },
            "fixes": self.ats.fixes,
            "parse_issues": self.ats.parse_issues,
            "naturalness": (
                {
                    "score": self.human.score,
                    "flags": [flag.model_dump() for flag in self.human.flags],
                }
                if self.human is not None
                else None
            ),
            "rounds": self.rounds,
            "score_history": self.score_history,
            "used_llm": self.used_llm,
            "rejected_rewrites": self.rejected_rewrites,
            "generated_at": self.generated_at.isoformat(),
        }
