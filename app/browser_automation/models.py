"""Data models for the Sprint 10 Browser Automation Engine."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, SecretStr


class PortalType(StrEnum):
    """Every portal with a registered adapter (see `portal.py` and `flows/`)."""

    LINKEDIN = "linkedin"
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    NAUKRI = "naukri"
    INDEED = "indeed"
    FOUNDIT = "foundit"
    WORKDAY = "workday"
    GENERIC = "generic"  # any other company career site, filled by label matching


class SubmissionStatus(StrEnum):
    SUBMITTED = "submitted"  # only ever set after a confirmation signal was seen
    FAILED = "failed"
    PARTIAL = "partial"  # submitted, but one or more questions were left unanswered
    FILLED = "filled"  # review mode: form filled, no confirmed submission before timeout
    NEEDS_ANSWERS = "needs_answers"  # required questions had no trustworthy answer
    NEEDS_RECONNECT = "needs_reconnect"  # board session missing/expired: run `connect`
    BLOCKED = "blocked"  # rate limit / captcha / security check; board backed off
    DEFERRED = "deferred"  # daily cap reached; retried by `retry`
    UNCONFIRMED = "unconfirmed"  # Submit clicked but no confirmation seen: check by hand
    ALREADY_APPLIED = "already_applied"  # the board says you applied before


class FormFieldType(StrEnum):
    """Known, first-class form fields `FormFiller` can populate deterministically."""

    FULL_NAME = "full_name"
    FIRST_NAME = "first_name"
    LAST_NAME = "last_name"
    LINKEDIN_URL = "linkedin_url"
    PORTFOLIO_URL = "portfolio_url"
    CURRENT_COMPANY = "current_company"
    CURRENT_TITLE = "current_title"
    EMAIL = "email"
    PHONE = "phone"
    ADDRESS = "address"
    EDUCATION = "education"
    EXPERIENCE = "experience"
    SKILLS = "skills"
    WORK_AUTHORIZATION = "work_authorization"
    VISA_SPONSORSHIP = "visa_sponsorship"
    NOTICE_PERIOD = "notice_period"
    SALARY_EXPECTATION = "salary_expectation"
    GITHUB_URL = "github_url"
    YEARS_OF_EXPERIENCE = "years_of_experience"
    CURRENT_CTC = "current_ctc"
    CONSENT = "consent"  # "I agree to the terms / privacy policy" checkboxes
    RESUME_UPLOAD = "resume_upload"
    COVER_LETTER_UPLOAD = "cover_letter_upload"


class QuestionInputType(StrEnum):
    TEXT = "text"
    DROPDOWN = "dropdown"
    RADIO = "radio"
    CHECKBOX = "checkbox"
    YES_NO = "yes_no"


class BrowserConfig(BaseModel):
    """Playwright/Chromium launch configuration."""

    headless: bool = True
    slow_mo_ms: int = Field(default=0, ge=0)
    viewport_width: int = Field(default=1280, gt=0)
    viewport_height: int = Field(default=800, gt=0)
    user_agent: str | None = None
    navigation_timeout_ms: float = Field(default=30_000.0, gt=0)


class LoginCredentials(BaseModel):
    """Portal login credentials, always supplied by the caller — never hardcoded."""

    username: str
    password: SecretStr


class SessionData(BaseModel):
    """A persisted browser session (cookies + local storage) for one portal/account."""

    portal: PortalType
    account_key: str
    storage_state_path: str
    saved_at: datetime
    expires_at: datetime | None = None


class FormFillOptions(BaseModel):
    """Applicant answers not present on `CareerProfile` — supplied per application.

    None of these belong on `CareerProfile` (Sprint 3.5) itself: work
    authorization, visa sponsorship, notice period, and salary expectation
    are per-application (or at least per-employer-policy) facts, not a
    stable part of a candidate's career history.
    """

    work_authorization: str | None = None
    visa_sponsorship_required: bool | None = None
    notice_period: str | None = None
    salary_expectation: str | None = None

    authorized_to_work: bool | None = None
    """Answer for Yes/No "Are you legally authorized to work ...?" questions."""
    current_ctc: str | None = None
    """Current annual CTC (India), e.g. "12 LPA" or "1200000"."""
    expected_ctc: str | None = None
    """Expected annual CTC (India). Falls back to `salary_expectation`."""
    years_of_experience: str | None = None
    """Overrides the total experience computed from the profile."""
    github_url: str | None = None
    accept_terms: bool | None = None
    """Tick "I agree to the terms / privacy policy" boxes. Unset = ask you first."""
    custom_answers: dict[str, str] = Field(default_factory=dict)
    """Your own answers to any other screening question, keyed by the question
    text (matching ignores case and punctuation)."""


class UnsupportedQuestion(BaseModel):
    """A form question `FormFiller` declined to guess an answer for."""

    label: str
    input_type: QuestionInputType
    selector: str
    reason: str


class FormFillResult(BaseModel):
    """Outcome of one `FormFiller.fill()` pass."""

    filled_fields: list[FormFieldType] = Field(default_factory=list)
    unsupported_questions: list[UnsupportedQuestion] = Field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        return not self.unsupported_questions


class UploadResult(BaseModel):
    """Outcome of one document upload."""

    field_type: FormFieldType
    file_path: str
    uploaded: bool


class SubmissionResult(BaseModel):
    """The final outcome of one application submission attempt."""

    status: SubmissionStatus
    portal: PortalType
    company: str
    job_id: str
    application_url: str
    application_id: str | None = None
    submitted_at: datetime
    screenshot_path: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
