"""ATS match scoring, natural-writing checks and honest resume tailoring.

- `AtsScorer.score(resume, job)` -> `AtsReport` (0-100 + breakdown + fixes)
- `Humanizer.check(markdown)` -> `HumanReport` (naturalness 0-100 + flagged lines)
- `ResumeTailor.tailor(job, profile, document=...)` -> `TailorResult`

See docs/ats.md.
"""

from app.ats.humanizer import Humanizer
from app.ats.models import AtsBreakdown, AtsReport, AtsSettings, HumanReport, TailorResult
from app.ats.scorer import AtsScorer
from app.ats.tailor import ResumeTailor

__all__ = [
    "AtsBreakdown",
    "AtsReport",
    "AtsScorer",
    "AtsSettings",
    "HumanReport",
    "Humanizer",
    "ResumeTailor",
    "TailorResult",
]
