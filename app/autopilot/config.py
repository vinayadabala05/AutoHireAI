"""Autopilot configuration: one YAML file that says what to search, how to
filter, how picky to be, and whether to actually submit.

Every section reuses an existing model rather than redefining it:
`JobSearchQuery`/`JobSearchPreferences` (Sprint 7), `MonitoringFilterCriteria`
(Sprint 11), `DecisionThresholds` (Sprint 9), and `FormFillOptions`
(Sprint 10). This module only adds the glue that the earlier sprints left
to "the caller": which company boards to watch, the run mode, and caps.
"""

from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from app.application_planning.decision import DecisionThresholds
from app.ats.models import AtsSettings
from app.browser_automation.boards import BoardApplySettings
from app.browser_automation.models import FormFillOptions
from app.job_discovery.models import JobProviderName, JobSearchPreferences, JobSearchQuery
from app.job_monitoring.models import MonitoringFilterCriteria

DEFAULT_CONFIG_PATH = Path("config/autohire.yaml")


class RunMode(StrEnum):
    """How far the pipeline goes for a job it decided to apply to.

    - `dry_run`: generate the tailored resume + cover letter and save them to
      disk. No browser is opened and nothing is sent anywhere.
    - `review`: open a visible browser, fill the form and upload documents,
      then wait for *you* to check it and click Submit yourself.
    - `submit`: fill, upload, and click Submit automatically.
    """

    DRY_RUN = "dry_run"
    REVIEW = "review"
    SUBMIT = "submit"


class CompanyBoard(BaseModel):
    """One company's public job board to watch.

    `board_token` is the slug in the board URL, e.g. `stripe` for
    `boards.greenhouse.io/stripe`, `netflix` for `jobs.lever.co/netflix`,
    `Visa` for `jobs.smartrecruiters.com/Visa`. Workday has no slug: give the
    career-site `url` instead, e.g.
    `https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite`.
    """

    provider: JobProviderName
    board_token: str = ""
    url: str | None = None
    company_name: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    """Provider-specific options, e.g. `{fetch_details: false}` for Workday."""

    @model_validator(mode="after")
    def _normalise_link(self) -> "CompanyBoard":
        """A pasted platform link (`boards.greenhouse.io/stripe`) becomes its token."""
        from app.job_discovery.board_links import normalise_token

        self.board_token = normalise_token(self.provider, self.board_token.strip())
        return self

    def setup_problem(self) -> str | None:
        """Why this entry cannot work (wrong platform, homepage only...), or None."""
        from app.job_discovery.board_links import setup_problem

        return setup_problem(self.provider, self.board_token, self.url)

    @model_validator(mode="after")
    def _check_board(self) -> "CompanyBoard":
        from app.job_discovery.providers import SEARCH_PROVIDERS

        if self.provider in SEARCH_PROVIDERS:
            raise ValueError(
                f"'{self.provider.value}' is a keyword-search board; list it under `searches:`"
            )
        if self.provider is JobProviderName.WORKDAY and not (self.url or self.board_token):
            raise ValueError("workday companies need `url:` (the career-site URL)")
        if not (self.board_token or self.url):
            raise ValueError(f"{self.provider.value} companies need `board_token:`")
        return self

    @property
    def locator(self) -> str:
        """What the provider is constructed with: the URL for Workday, else the token."""
        return self.url or self.board_token


class BoardSearch(BaseModel):
    """A keyword search on a whole job board (not one company's board).

    `board` is one of `linkedin`, `naukri`, `foundit`, `unstop`, `jsearch`
    (Google for Jobs: Indeed, Glassdoor, ZipRecruiter, company sites; needs
    `JSEARCH_API_KEY`) or `adzuna` (needs `ADZUNA_APP_ID`/`ADZUNA_APP_KEY`).
    Every keyword is searched in every location; results are capped at `limit`.
    """

    board: JobProviderName
    keywords: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    limit: int = Field(default=50, gt=0)
    max_pages: int = Field(default=3, gt=0, le=20)
    """Hard cap on result pages fetched per keyword/location pair."""
    page_delay_seconds: float = Field(default=1.5, ge=0)
    """Polite pause between consecutive requests to the board."""
    options: dict[str, Any] = Field(default_factory=dict)
    """Board-specific options, e.g. `{country: in, date_posted: week}` for jsearch,
    `{f_TPR: r604800}` for linkedin. See docs/autopilot.md."""

    @field_validator("board")
    @classmethod
    def _search_board(cls, board: JobProviderName) -> JobProviderName:
        from app.job_discovery.providers import SEARCH_PROVIDERS

        if board not in SEARCH_PROVIDERS:
            allowed = ", ".join(sorted(p.value for p in SEARCH_PROVIDERS))
            raise ValueError(
                f"'{board.value}' is a company board; list it under `companies:`. "
                f"Search boards: {allowed}"
            )
        return board


class AutopilotConfig(BaseModel):
    profile_path: Path = Path("config/profile.yaml")
    mode: RunMode = RunMode.DRY_RUN

    companies: list[CompanyBoard] = Field(default_factory=list)
    searches: list[BoardSearch] = Field(default_factory=list)
    """Keyword searches on job boards (LinkedIn, Naukri, Foundit, Unstop, JSearch, Adzuna)."""
    target_roles: list[str] = Field(default_factory=list)
    """Job titles you want, e.g. "backend engineer". A job is considered only
    if every word of at least one entry appears in its title. Empty = any title."""

    exclude_title_keywords: list[str] = Field(default_factory=list)
    """Skip any job whose title contains one of these, e.g. "intern", "manager"."""
    query: JobSearchQuery = Field(default_factory=JobSearchQuery)
    filters: MonitoringFilterCriteria = Field(default_factory=MonitoringFilterCriteria)
    preferences: JobSearchPreferences = Field(default_factory=JobSearchPreferences)
    thresholds: DecisionThresholds = Field(default_factory=DecisionThresholds)
    form_answers: FormFillOptions = Field(default_factory=FormFillOptions)
    ats: AtsSettings = Field(default_factory=AtsSettings)
    """ATS scoring and honest resume tailoring per job (see docs/ats.md)."""
    boards: BoardApplySettings = Field(default_factory=BoardApplySettings)
    """Job-board auto-apply: per-board mode/daily cap, delays, back-off (docs/autopilot.md)."""

    max_applications_per_run: int = Field(default=5, gt=0)
    """Hard cap on how many jobs are prepared/applied to in one run. The
    best-scoring jobs go first; the rest stay untouched for the next run."""

    polling_interval_minutes: float = Field(default=60.0, gt=0)
    enhance_with_llm: bool = True
    """Use the configured LLM to tailor wording. Automatically disabled
    (with a warning) when no API key is configured."""

    resume_file: Path | None = None
    """Upload this file (e.g. your own PDF) instead of the generated resume."""

    headless: bool = True
    """Ignored in `review` mode, which always shows the browser."""

    review_timeout_seconds: int = Field(default=600, gt=0)
    data_dir: Path = Path("data/autopilot")

    @classmethod
    def load(cls, path: Path | str = DEFAULT_CONFIG_PATH) -> "AutopilotConfig":
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(
                f"Autopilot config not found at '{path}'. "
                "Run `python -m app.autopilot init` to create one."
            )
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls.model_validate(data)

    @property
    def history_path(self) -> Path:
        # Dry runs keep their own ledger so a rehearsal never stops a later
        # real run from applying to the same job.
        name = "dry_run_history.jsonl" if self.mode is RunMode.DRY_RUN else "history.jsonl"
        return self.data_dir / name

    @property
    def applications_dir(self) -> Path:
        return self.data_dir / "applications"
