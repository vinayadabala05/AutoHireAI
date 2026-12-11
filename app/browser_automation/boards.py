"""Per-board auto-apply settings: `AutopilotConfig.boards`.

Job boards (LinkedIn, Naukri, Indeed, Foundit) are not company ATSs: you
apply from your own logged-in account, and their terms of service prohibit
automated applying. Accounts that apply too fast or too often get
restricted. The defaults here are deliberately conservative:

- `mode: review` for every job board, even when the global mode is
  `submit`: the form is filled and *you* click Submit. Override per board.
- a daily cap per board, randomized 2-6 s pauses between actions, one
  application at a time per board, and a 20-minute back-off whenever a
  rate-limit / captcha / security-check page shows up.

Example (`config/autohire.yaml`):

    boards:
      linkedin: {mode: review, daily_cap: 25}
      naukri: {mode: submit, daily_cap: 40}
      min_delay_seconds: 2
      max_delay_seconds: 6
      backoff_minutes: 20
"""

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field, model_validator


class Board(StrEnum):
    """Boards that need a logged-in session (`python -m app.autopilot connect <board>`)."""

    LINKEDIN = "linkedin"
    NAUKRI = "naukri"
    INDEED = "indeed"
    FOUNDIT = "foundit"
    GLASSDOOR = "glassdoor"
    WORKDAY = "workday"


class BoardMode(StrEnum):
    """How far auto-apply goes on one board (never further than the global mode)."""

    REVIEW = "review"  # fill everything, you click Submit
    SUBMIT = "submit"  # click Submit too


# Boards whose terms prohibit automation: review by default, capped per day.
JOB_BOARDS: frozenset[str] = frozenset({"linkedin", "naukri", "indeed", "foundit", "glassdoor"})


class BoardSettings(BaseModel):
    mode: BoardMode | None = None
    """`None` = the default: `review` for job boards, the global mode otherwise."""
    daily_cap: int | None = Field(default=None, ge=0)
    """Max applications per calendar day. `None` = default; 0 = unlimited."""


_DEFAULT_CAPS: dict[str, int] = {
    "linkedin": 25,
    "naukri": 40,
    "indeed": 25,
    "foundit": 40,
    "glassdoor": 25,
}


class BoardApplySettings(BaseModel):
    linkedin: BoardSettings = Field(default_factory=BoardSettings)
    naukri: BoardSettings = Field(default_factory=BoardSettings)
    indeed: BoardSettings = Field(default_factory=BoardSettings)
    foundit: BoardSettings = Field(default_factory=BoardSettings)
    glassdoor: BoardSettings = Field(default_factory=BoardSettings)
    workday: BoardSettings = Field(default_factory=BoardSettings)

    min_delay_seconds: float = Field(default=2.0, ge=0)
    max_delay_seconds: float = Field(default=6.0, ge=0)
    """Random pause between browser actions on any board/site."""
    backoff_minutes: float = Field(default=20.0, ge=0)
    """How long a board is left alone after a rate-limit/captcha/security page."""

    generic_sites: bool = True
    """Fill unknown company career sites by label matching (generic adapter)."""

    ai_answers: bool = True
    """Let the LLM answer low-risk free-text questions from your profile facts."""
    ai_min_confidence: float = Field(default=0.75, ge=0, le=1)

    answers_path: Path | None = None
    """Answer memory. Default: `<data_dir>/answers.json` (data/autopilot/answers.json)."""
    sessions_dir: Path | None = None
    """Logged-in board sessions. Default: `<data_dir>/../sessions` (data/sessions)."""
    workday_email: str | None = None
    """Email for Workday accounts. Default: the profile email."""

    connect_timeout_seconds: int = Field(default=300, gt=0)

    @model_validator(mode="after")
    def _delays_ordered(self) -> "BoardApplySettings":
        if self.max_delay_seconds < self.min_delay_seconds:
            raise ValueError("max_delay_seconds must be >= min_delay_seconds")
        return self

    def settings_for(self, board: str | None) -> BoardSettings:
        value = getattr(self, board, None) if board else None
        return value if isinstance(value, BoardSettings) else BoardSettings()

    def mode_for(self, board: str | None) -> BoardMode | None:
        """Configured mode for `board`; `None` means "follow the global mode"."""
        configured = self.settings_for(board).mode
        if configured is not None:
            return configured
        return BoardMode.REVIEW if board in JOB_BOARDS else None

    def should_submit(self, board: str | None, global_submit: bool) -> bool:
        """Whether to click the final Submit for a job on `board`."""
        if not global_submit:
            return False
        return self.mode_for(board) is not BoardMode.REVIEW

    def daily_cap(self, board: str | None) -> int:
        """0 = unlimited."""
        configured = self.settings_for(board).daily_cap
        if configured is not None:
            return configured
        return _DEFAULT_CAPS.get(board or "", 0)

    def resolve_answers_path(self, data_dir: Path) -> Path:
        return self.answers_path or data_dir / "answers.json"

    def resolve_sessions_dir(self, data_dir: Path) -> Path:
        return self.sessions_dir or data_dir.parent / "sessions"
