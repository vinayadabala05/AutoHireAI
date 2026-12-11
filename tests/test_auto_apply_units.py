"""Unit tests for job-board auto-apply building blocks: routing, label
matching, answer priority + memory, safety caps/back-off, board sessions.

No browser and no network: pages are `tests.auto_apply_fixtures` fakes.
"""

import json
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.browser_automation.answers import (
    AnswerMemory,
    AnswerSource,
    ScreeningAnswerer,
    ScreeningQuestion,
    match_option,
    normalise_question,
)
from app.browser_automation.board_sessions import (
    BoardSessionManager,
    ConnectState,
    workday_tenant,
)
from app.browser_automation.boards import BoardApplySettings, BoardMode, BoardSettings
from app.browser_automation.field_matching import FieldHints, classify_field
from app.browser_automation.models import FormFieldType, FormFillOptions, PortalType
from app.browser_automation.routing import route_job, route_url
from app.browser_automation.safety import BoardSafetyGuard, detect_block
from app.browser_automation.smart_filler import SmartFormFiller
from tests.auto_apply_fixtures import FlowFakeContext, FlowFakePage, field
from tests.job_discovery_fixtures import sample_job
from tests.resume_fixtures import sample_career_profile

# --- routing -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("metadata", "source_url", "portal", "url"),
    [
        (
            {"board": "linkedin", "easy_apply": True},
            "https://www.linkedin.com/jobs/view/1",
            PortalType.LINKEDIN,
            "https://www.linkedin.com/jobs/view/1",
        ),
        (
            {
                "board": "linkedin",
                "easy_apply": False,
                "apply_url": "https://boards.greenhouse.io/acme/jobs/9",
            },
            "https://www.linkedin.com/jobs/view/2",
            PortalType.GREENHOUSE,
            "https://boards.greenhouse.io/acme/jobs/9",
        ),
        (
            {"board": "linkedin", "apply_url": "https://careers.acme.com/apply/7"},
            "https://www.linkedin.com/jobs/view/3",
            PortalType.GENERIC,
            "https://careers.acme.com/apply/7",
        ),
        (
            {"board": "naukri"},
            "https://www.naukri.com/job-listings-x-123",
            PortalType.NAUKRI,
            "https://www.naukri.com/job-listings-x-123",
        ),
        (
            {"board": "foundit"},
            "https://www.foundit.in/job/abc",
            PortalType.FOUNDIT,
            "https://www.foundit.in/job/abc",
        ),
        (
            {"board": "indeed"},
            "https://in.indeed.com/viewjob?jk=1",
            PortalType.INDEED,
            "https://in.indeed.com/viewjob?jk=1",
        ),
        (
            {"board": "adzuna", "apply_url": "https://acme.wd5.myworkdayjobs.com/en-US/ext/job/1"},
            "https://www.adzuna.in/details/1",
            PortalType.WORKDAY,
            "https://acme.wd5.myworkdayjobs.com/en-US/ext/job/1",
        ),
        (
            {"board": "workday"},
            "https://jobs.acme.com/job/1",
            PortalType.WORKDAY,
            "https://jobs.acme.com/job/1",
        ),
        (
            {"board": "company_site"},
            "https://acme.com/careers/42",
            PortalType.GENERIC,
            "https://acme.com/careers/42",
        ),
        (
            {"board": "lever"},
            "https://jobs.lever.co/acme/1",
            PortalType.LEVER,
            "https://jobs.lever.co/acme/1",
        ),
    ],
)
def test_route_job(metadata: dict, source_url: str, portal: PortalType, url: str) -> None:
    route = route_job(sample_job(source_url=source_url, metadata=metadata))
    assert route is not None
    assert route.portal is portal
    assert route.url == url


def test_route_job_legacy_jobs_keep_old_behaviour() -> None:
    assert route_job(sample_job(source_url="https://apply.workable.com/acme/j/1/")) is None
    legacy = route_job(sample_job(source_url="https://boards.greenhouse.io/acme/jobs/1"))
    assert legacy is not None and legacy.portal is PortalType.GREENHOUSE


def test_route_job_generic_can_be_disabled_and_glassdoor_uses_its_session() -> None:
    job = sample_job(source_url="https://acme.com/careers/1", metadata={"board": "other"})
    assert route_job(job, generic_sites=False) is None
    glassdoor = route_job(
        sample_job(
            source_url="https://www.glassdoor.co.in/job-listing/x", metadata={"board": "glassdoor"}
        )
    )
    assert glassdoor is not None
    assert glassdoor.portal is PortalType.GENERIC and glassdoor.session_board == "glassdoor"


def test_route_session_and_safety_boards() -> None:
    linkedin = route_url("https://www.linkedin.com/jobs/view/1")
    workday = route_url("https://x.wd1.myworkdayjobs.com/a")
    generic = route_url("https://acme.com/jobs/1")
    assert linkedin is not None and linkedin.session_board == "linkedin"
    assert (
        workday is not None and workday.session_board is None and workday.safety_board == "workday"
    )
    assert generic is not None and generic.safety_board is None
    assert workday_tenant("https://acme.wd5.myworkdayjobs.com/en-US/x") == "acme.wd5"


# --- label matching ------------------------------------------------------------


@pytest.mark.parametrize(
    ("hints", "expected"),
    [
        (FieldHints(label="First Name *"), FormFieldType.FIRST_NAME),
        (FieldHints(label="Surname"), FormFieldType.LAST_NAME),
        (FieldHints(label="Full name"), FormFieldType.FULL_NAME),
        (FieldHints(label="", name="email_address"), FormFieldType.EMAIL),
        (FieldHints(placeholder="Mobile number"), FormFieldType.PHONE),
        (FieldHints(name="urls[LinkedIn]"), FormFieldType.LINKEDIN_URL),
        (FieldHints(label="GitHub profile"), FormFieldType.GITHUB_URL),
        (FieldHints(label="Portfolio / Website"), FormFieldType.PORTFOLIO_URL),
        (FieldHints(label="Current Company"), FormFieldType.CURRENT_COMPANY),
        (FieldHints(label="Total experience (in years)"), FormFieldType.YEARS_OF_EXPERIENCE),
        (FieldHints(label="Notice Period"), FormFieldType.NOTICE_PERIOD),
        (FieldHints(label="Expected CTC (LPA)"), FormFieldType.SALARY_EXPECTATION),
        (FieldHints(label="Current CTC"), FormFieldType.CURRENT_CTC),
        (
            FieldHints(aria_label="Are you legally authorized to work in India?"),
            FormFieldType.WORK_AUTHORIZATION,
        ),
        (FieldHints(label="Will you require visa sponsorship?"), FormFieldType.VISA_SPONSORSHIP),
        (FieldHints(label="Current location"), FormFieldType.ADDRESS),
        (FieldHints(label="Resume/CV", input_type="file"), FormFieldType.RESUME_UPLOAD),
        (FieldHints(label="Cover Letter", input_type="file"), FormFieldType.COVER_LETTER_UPLOAD),
        (
            FieldHints(label="I agree to the privacy policy", input_type="checkbox"),
            FormFieldType.CONSENT,
        ),
    ],
)
def test_classify_field(hints: FieldHints, expected: FormFieldType) -> None:
    assert classify_field(hints) is expected


@pytest.mark.parametrize(
    "label",
    [
        "How many years of experience do you have with Kubernetes?",
        "Are you willing to relocate to our Pune location?",
        "Why do you want to work here?",
    ],
)
def test_classify_field_leaves_custom_questions_alone(label: str) -> None:
    assert classify_field(FieldHints(label=label)) is None


async def test_smart_filler_fills_by_label_and_reports_unanswered_required() -> None:
    page = FlowFakePage()
    page.fields = [
        field("First name", "#f", required=True),
        field("Last name", "#l", required=True),
        field("Email", "#e", required=True),
        field("Phone", "#p"),
        field("LinkedIn Profile", "#li"),
        field("Notice period", "#n", required=True),
        field("Expected CTC", "#ctc", required=True),
        field(
            "Will you require visa sponsorship?",
            "#v1",
            input_type="radio",
            options=["Yes", "No"],
            option_selectors=["#v1", "#v2"],
            required=True,
        ),
        field("Resume", "#resume", input_type="file", required=True),
        field("Describe a hard bug you fixed", "#q", input_type="textarea", required=True),
        field("Already filled", "#pre", value="kept"),
    ]
    options = FormFillOptions(
        notice_period="30 days", expected_ctc="18 LPA", visa_sponsorship_required=False
    )
    filler = SmartFormFiller(ScreeningAnswerer(sample_career_profile(), options))
    uploads: list[tuple[str, FormFieldType]] = []

    async def upload(selector: str, kind: FormFieldType) -> bool:
        uploads.append((selector, kind))
        return True

    report = await filler.fill(page, upload=upload)

    assert page.filled["#f"] == "Jordan"
    assert page.filled["#l"] == "Smith"
    assert page.filled["#e"] == "jordan.smith@example.com"
    assert page.filled["#li"] == "https://linkedin.com/in/jordansmith"
    assert page.filled["#n"] == "30 days"
    assert page.filled["#ctc"] == "18 LPA"
    assert "#v2" in page.checked  # "No" to sponsorship
    assert "#pre" not in page.filled
    assert uploads == [("#resume", FormFieldType.RESUME_UPLOAD)]
    assert [q.label for q in report.unanswered] == ["Describe a hard bug you fixed"]
    sources = {a.question: a.source for a in report.answered}
    assert sources["First name"] is AnswerSource.PROFILE
    assert sources["Notice period"] is AnswerSource.FORM_ANSWERS


# --- answers -------------------------------------------------------------------


class _FakeAI:
    def __init__(self, answer: str = "I enjoy distributed systems.", confidence: float = 0.9):
        self.result = (answer, confidence)
        self.calls: list[str] = []

    async def answer(self, question: ScreeningQuestion, facts: str) -> tuple[str, float] | None:
        self.calls.append(question.label)
        assert "Jordan Smith" in facts
        return self.result


async def test_answer_priority_profile_then_form_answers_then_memory_then_ai(
    tmp_path: Path,
) -> None:
    memory = AnswerMemory(tmp_path / "answers.json")
    memory.remember("Why do you want to join us?", "Remembered answer")
    memory.remember("Email", "should-not-win@example.com")
    ai = _FakeAI()
    answerer = ScreeningAnswerer(
        sample_career_profile(),
        FormFillOptions(custom_answers={"Preferred shift?": "Day shift"}),
        memory=memory,
        ai=ai,
    )

    email = await answerer.answer(ScreeningQuestion(label="Email"))
    custom = await answerer.answer(ScreeningQuestion(label="Preferred shift"))
    remembered = await answerer.answer(ScreeningQuestion(label="why do you want to JOIN us"))
    generated = await answerer.answer(ScreeningQuestion(label="Tell us about a project you led"))

    assert (email.answer, email.source) == ("jordan.smith@example.com", AnswerSource.PROFILE)
    assert (custom.answer, custom.source) == ("Day shift", AnswerSource.FORM_ANSWERS)
    assert (remembered.answer, remembered.source) == ("Remembered answer", AnswerSource.REMEMBERED)
    assert generated.source is AnswerSource.AI and generated.confidence == 0.9
    assert ai.calls == ["Tell us about a project you led"]


@pytest.mark.parametrize(
    "question",
    [
        ScreeningQuestion(label="Are you authorized to work in the US?"),
        ScreeningQuestion(label="Will you now or in the future require sponsorship?"),
        ScreeningQuestion(label="Have you ever been convicted of a criminal offence?"),
        ScreeningQuestion(label="Do you have a disability?"),
        ScreeningQuestion(label="Are you a protected veteran?"),
        ScreeningQuestion(label="Do you like Python?", input_type="radio", options=["Yes", "No"]),
        ScreeningQuestion(label="Years with Go", input_type="number"),
    ],
)
async def test_ai_never_answers_legal_choice_or_numeric_questions(
    question: ScreeningQuestion,
) -> None:
    ai = _FakeAI()
    answerer = ScreeningAnswerer(sample_career_profile(), FormFillOptions(), ai=ai)
    assert await answerer.answer(question) is None
    assert ai.calls == []


async def test_low_confidence_ai_answer_is_dropped() -> None:
    answerer = ScreeningAnswerer(
        sample_career_profile(), ai=_FakeAI(confidence=0.4), ai_min_confidence=0.75
    )
    assert await answerer.answer(ScreeningQuestion(label="Tell us about yourself")) is None


async def test_authorization_yes_no_comes_from_form_answers() -> None:
    answerer = ScreeningAnswerer(
        sample_career_profile(),
        FormFillOptions(authorized_to_work=True, work_authorization="Citizen"),
    )
    answer = await answerer.answer(
        ScreeningQuestion(
            label="Are you legally authorized to work in India?",
            input_type="radio",
            options=["Yes", "No"],
        )
    )
    assert (
        answer is not None and answer.answer == "Yes" and answer.source is AnswerSource.FORM_ANSWERS
    )


def test_answer_memory_round_trip_and_options(tmp_path: Path) -> None:
    memory = AnswerMemory(tmp_path / "answers.json")
    memory.remember("Are you willing to relocate? *", "yes", ["Yes", "No"])
    assert memory.lookup("are you willing to relocate", ["Yes", "No"]) == "Yes"
    assert memory.lookup("Are you willing to relocate?", ["Maybe"]) is None
    assert normalise_question("Notice Period (Required)*") == "notice period"
    stored = json.loads((tmp_path / "answers.json").read_text(encoding="utf-8"))
    assert "are you willing to relocate" in stored["answers"]
    assert memory.forget("Are you willing to relocate?") is True


@pytest.mark.parametrize(
    ("answer", "options", "expected"),
    [
        ("no", ["Yes", "No"], "No"),
        ("true", ["Yes, I am", "No, I am not"], "Yes, I am"),
        ("4", ["0-2 years", "3-5 years", "5+ years"], "3-5 years"),
        ("7", ["0-2 years", "3-5 years", "5+ years"], "5+ years"),
        ("30 days", ["15 days or less", "30 days", "60 days"], "30 days"),
        ("purple", ["Yes", "No"], None),
    ],
)
def test_match_option(answer: str, options: list[str], expected: str | None) -> None:
    assert match_option(answer, options) == expected


# --- safety --------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def test_board_settings_defaults_and_overrides() -> None:
    settings = BoardApplySettings(naukri=BoardSettings(mode=BoardMode.SUBMIT, daily_cap=5))
    assert settings.daily_cap("linkedin") == 25
    assert settings.daily_cap("indeed") == 25
    assert settings.daily_cap("foundit") == 40
    assert settings.daily_cap("naukri") == 5
    assert settings.daily_cap(None) == 0
    assert settings.should_submit("linkedin", global_submit=True) is False  # review by default
    assert settings.should_submit("naukri", global_submit=True) is True  # overridden
    assert settings.should_submit("naukri", global_submit=False) is False  # never past global
    assert settings.should_submit("workday", global_submit=True) is True
    assert settings.should_submit(None, global_submit=True) is True
    with pytest.raises(ValueError):
        BoardApplySettings(min_delay_seconds=5, max_delay_seconds=1)


def test_daily_cap_defers_and_resets_next_day(tmp_path: Path) -> None:
    clock = _Clock()
    guard = BoardSafetyGuard(
        BoardApplySettings(linkedin=BoardSettings(daily_cap=2)),
        tmp_path / "usage.json",
        clock=clock,
    )
    assert guard.check("linkedin") is None
    guard.record_attempt("linkedin")
    guard.record_attempt("linkedin")
    status, reason = guard.check("linkedin")
    assert status == "deferred" and "2/2" in reason
    assert guard.remaining_today("linkedin") == 0
    clock.now += timedelta(days=1)
    assert guard.check("linkedin") is None


def test_block_backs_off_for_configured_minutes(tmp_path: Path) -> None:
    clock = _Clock()
    guard = BoardSafetyGuard(
        BoardApplySettings(backoff_minutes=20), tmp_path / "u.json", clock=clock
    )
    guard.record_block("indeed")
    assert guard.check("indeed")[0] == "blocked"
    assert guard.check("naukri") is None
    clock.now += timedelta(minutes=19)
    assert guard.check("indeed") is not None
    clock.now += timedelta(minutes=2)
    assert guard.check("indeed") is None


async def test_pause_is_random_within_range(tmp_path: Path) -> None:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    guard = BoardSafetyGuard(
        BoardApplySettings(), tmp_path / "u.json", sleep=sleep, rng=random.Random(1)
    )
    for _ in range(20):
        await guard.pause()
    assert all(2.0 <= s <= 6.0 for s in slept) and len(set(slept)) > 1


async def test_one_application_at_a_time_per_board(tmp_path: Path) -> None:
    guard = BoardSafetyGuard(BoardApplySettings(), tmp_path / "u.json")
    async with guard.slot("linkedin"):
        assert guard.is_busy("linkedin")
        assert not guard.is_busy("naukri")
    assert not guard.is_busy("linkedin")


async def test_detect_block_by_selector_and_text() -> None:
    page = FlowFakePage()
    assert await detect_block(page) is None
    page.body_text = "Backend role: design rate limiting for our API"  # not a block page
    assert await detect_block(page) is None
    page.body_text = "We noticed unusual activity from your account"
    assert "unusual activity" in (await detect_block(page) or "")
    page.body_text = ""
    page.present.add("iframe[src*='challenges.cloudflare.com']")
    assert "captcha" in (await detect_block(page) or "")


# --- sessions ------------------------------------------------------------------


def _write_state(manager: BoardSessionManager, key: str, cookies: list[dict]) -> None:
    path = manager.storage_state_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cookies": cookies}), encoding="utf-8")


def test_offline_check_uses_auth_cookie_expiry(tmp_path: Path) -> None:
    manager = BoardSessionManager(tmp_path / "sessions")
    assert manager.offline_check("linkedin").connected is False
    _write_state(
        manager,
        "linkedin",
        [{"name": "li_at", "domain": ".linkedin.com", "expires": time.time() + 3600}],
    )
    assert manager.offline_check("linkedin").valid is True
    _write_state(
        manager,
        "linkedin",
        [{"name": "li_at", "domain": ".linkedin.com", "expires": time.time() - 10}],
    )
    info = manager.offline_check("linkedin")
    assert info.connected and info.valid is False


def test_mark_invalid_means_no_session_until_reconnected(tmp_path: Path) -> None:
    manager = BoardSessionManager(tmp_path / "sessions")
    _write_state(manager, "naukri", [{"name": "x", "domain": ".naukri.com", "expires": -1}])
    assert manager.has_session("naukri")
    manager.mark_invalid("naukri", "logged out")
    assert not manager.has_session("naukri")
    assert manager.offline_check("naukri").reason == "logged out"
    assert manager.disconnect("naukri") is True
    assert not manager.storage_state_path("naukri").exists()


class _FakePersistentContext(FlowFakeContext):
    def __init__(self, page: FlowFakePage) -> None:
        super().__init__()
        self.pages = [page]

    async def new_page(self) -> FlowFakePage:
        return self.pages[0]


def _launcher(context: _FakePersistentContext):  # noqa: ANN202
    from contextlib import asynccontextmanager

    calls: list[tuple[Path, bool]] = []

    @asynccontextmanager
    async def launch(profile_dir: Path, headless: bool):  # noqa: ANN202
        calls.append((profile_dir, headless))
        yield context

    return launch, calls


async def test_connect_waits_for_login_then_saves_session(tmp_path: Path) -> None:
    page = FlowFakePage()
    context = _FakePersistentContext(page)
    launch, calls = _launcher(context)
    polls = {"n": 0}

    def login_after_two_polls(p: FlowFakePage, url: str) -> None:
        assert url == "https://www.linkedin.com/login"

    page.on_goto = login_after_two_polls
    manager = BoardSessionManager(tmp_path / "s", launcher=launch, poll_seconds=0)

    original_count = page.locator

    def locator(selector: str):  # noqa: ANN202
        polls["n"] += 1
        if polls["n"] > 2:
            page.present.add(selector)
        return original_count(selector)

    page.locator = locator  # type: ignore[method-assign]
    status = await manager.connect("linkedin", timeout_seconds=5)

    assert status.state is ConnectState.CONNECTED
    assert calls == [(tmp_path / "s" / "linkedin" / "profile", False)]  # visible browser
    assert manager.storage_state_path("linkedin").exists()
    assert manager.connect_status("linkedin").state is ConnectState.CONNECTED
    sessions = await manager.list_sessions()
    assert next(s for s in sessions if s.board == "linkedin").connected


async def test_connect_times_out_and_workday_needs_url(tmp_path: Path) -> None:
    launch, _ = _launcher(_FakePersistentContext(FlowFakePage()))
    manager = BoardSessionManager(tmp_path / "s", launcher=launch, poll_seconds=0)
    status = await manager.connect("naukri", timeout_seconds=0)
    assert status.state is ConnectState.TIMED_OUT
    assert not manager.storage_state_path("naukri").exists()
    workday = await manager.connect("workday")
    assert workday.state is ConnectState.FAILED
    assert manager.key("workday", "https://acme.wd1.myworkdayjobs.com/x") == "workday/acme.wd1"
