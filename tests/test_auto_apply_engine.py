"""End-to-end tests for `AutoApplyEngine` and the flow adapters, on fake pages.

No real browser and no network request to any job site: every page is a
`FlowFakePage` whose present selectors / form fields are scripted.
"""

import json
from pathlib import Path

import pytest

from app.autopilot.dispatcher import _to_dispatch_outcome
from app.browser_automation.activity import ActivityLog
from app.browser_automation.auto_apply import ApplyOutcome, ApplyRequest, AutoApplyEngine
from app.browser_automation.boards import BoardApplySettings, BoardMode, BoardSettings
from app.browser_automation.flows import base as flow_base
from app.browser_automation.flows.generic import SELECTORS as GENERIC
from app.browser_automation.flows.linkedin import SELECTORS as LINKEDIN
from app.browser_automation.flows.naukri import SELECTORS as NAUKRI
from app.browser_automation.models import FormFillOptions, PortalType, SubmissionStatus
from app.browser_automation.routing import route_job
from app.browser_automation.service import BrowserAutomationService
from app.job_monitoring.models import ProcessingOutcome
from tests.auto_apply_fixtures import FakePagePool, FlowFakePage, field
from tests.job_discovery_fixtures import sample_job
from tests.resume_fixtures import sample_career_profile


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flow_base, "WAIT_SCALE", 0.0)


def _settings(**overrides: object) -> BoardApplySettings:
    values: dict[str, object] = {"min_delay_seconds": 0, "max_delay_seconds": 0}
    values.update(overrides)
    return BoardApplySettings(**values)  # type: ignore[arg-type]


def _engine(
    tmp_path: Path, page: FlowFakePage, **settings: object
) -> tuple[AutoApplyEngine, FakePagePool]:
    pool = FakePagePool(page)
    engine = AutoApplyEngine(
        _settings(**settings),
        tmp_path / "autopilot",
        pages=pool,
        activity=ActivityLog(tmp_path / "autopilot" / "activity.jsonl"),
        review_poll_seconds=0,
    )
    return engine, pool


def _connect(engine: AutoApplyEngine, key: str) -> None:
    path = engine.sessions.storage_state_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"cookies": []}', encoding="utf-8")


def _request(job_metadata: dict, url: str, *, submit: bool = True, **kw: object) -> ApplyRequest:
    job = sample_job(source_url=url, metadata=job_metadata)
    route = route_job(job)
    assert route is not None
    values: dict[str, object] = {
        "job_id": "job-" + str(abs(hash(url)) % 10_000),
        "job": job,
        "route": route,
        "profile": sample_career_profile(),
        "options": FormFillOptions(notice_period="30 days"),
        "global_submit": submit,
        "resume_path": Path("resume.pdf"),
        "review_timeout_seconds": 0,
        "headless": False,
    }
    values.update(kw)
    return ApplyRequest(**values)  # type: ignore[arg-type]


def _company_form(page: FlowFakePage, *, extra: list[dict] | None = None) -> None:
    page.fields = [
        field("Full name", "#name", required=True),
        field("Email", "#email", required=True),
        field("Resume", "#cv", input_type="file", required=True),
        *(extra or []),
    ]
    page.present.add(GENERIC["submit"])
    page.on_click[GENERIC["submit"]] = lambda p: p.present.add(GENERIC["success"])


async def test_generic_site_submits_only_after_confirmation(tmp_path: Path) -> None:
    page = FlowFakePage()
    _company_form(page)
    engine, _ = _engine(tmp_path, page)
    seen = engine.activity.subscribe()

    outcome = await engine.apply(_request({"board": "company_site"}, "https://acme.com/careers/1"))

    assert outcome.status is SubmissionStatus.SUBMITTED
    assert page.filled["#name"] == "Jordan Smith"
    assert page.uploads == {"#cv": "resume.pdf"}
    assert GENERIC["submit"] in page.clicked
    assert outcome.screenshot_path and Path(outcome.screenshot_path).exists()
    steps = [json.loads(line)["step"] for line in engine.activity.path.read_text().splitlines()]
    assert steps[0] == "start" and steps[-1] == "result" and "answer" in steps
    first = await seen.get()
    assert first.step == "start" and first.job_id == outcome_job_id(engine)
    seen.close()


def outcome_job_id(engine: AutoApplyEngine) -> str | None:
    return engine.activity.recent(1)[0].job_id


async def test_generic_site_without_confirmation_is_unconfirmed(tmp_path: Path) -> None:
    page = FlowFakePage()
    _company_form(page)
    page.on_click.clear()  # Submit shows nothing
    engine, _ = _engine(tmp_path, page)
    outcome = await engine.apply(_request({"board": "other"}, "https://acme.com/careers/2"))
    assert outcome.status is SubmissionStatus.UNCONFIRMED


async def test_unanswered_required_question_records_needs_answers_then_answers_are_remembered(
    tmp_path: Path,
) -> None:
    page = FlowFakePage()
    _company_form(
        page,
        extra=[
            field(
                "Are you willing to relocate?",
                "#rel",
                input_type="select",
                options=["Yes", "No"],
                required=True,
            )
        ],
    )
    engine, _ = _engine(tmp_path, page)
    request = _request({"board": "company_site"}, "https://acme.com/careers/3")

    outcome = await engine.apply(request)

    assert outcome.status is SubmissionStatus.NEEDS_ANSWERS
    assert GENERIC["submit"] not in page.clicked  # never submitted incomplete
    pending = engine.pending.get(request.job_id)
    assert pending is not None and [q.label for q in pending.questions] == [
        "Are you willing to relocate?"
    ]

    service = BrowserAutomationService(engine=engine)
    assert [p.job_id for p in service.pending_questions()] == [request.job_id]
    updated = service.submit_answers(request.job_id, {"Are you willing to relocate?": "yes"})
    assert updated is not None and updated.questions == []
    assert engine.memory.lookup("are you willing to relocate", ["Yes", "No"]) == "Yes"

    retried = await engine.apply(request)
    assert retried.status is SubmissionStatus.SUBMITTED
    assert page.filled["#rel"] == "Yes"
    assert {a.source.value for a in retried.answered} >= {"profile", "remembered"}
    assert engine.pending.get(request.job_id) is None


async def test_board_without_session_needs_reconnect_without_opening_a_browser(
    tmp_path: Path,
) -> None:
    engine, pool = _engine(tmp_path, FlowFakePage())
    request = _request(
        {"board": "linkedin", "easy_apply": True}, "https://www.linkedin.com/jobs/view/1"
    )
    outcome = await engine.apply(request)
    assert outcome.status is SubmissionStatus.NEEDS_RECONNECT
    assert "connect linkedin" in outcome.message
    assert pool.requests == []
    assert engine.pending.get(request.job_id).status == "needs_reconnect"


async def test_expired_session_detected_at_apply_time(tmp_path: Path) -> None:
    page = FlowFakePage()  # no logged-in avatar on the page
    engine, pool = _engine(tmp_path, page)
    _connect(engine, "naukri")
    outcome = await engine.apply(
        _request({"board": "naukri"}, "https://www.naukri.com/job-listings-1")
    )
    assert outcome.status is SubmissionStatus.NEEDS_RECONNECT
    assert pool.requests == [("naukri", False)]
    assert not engine.sessions.has_session("naukri")  # marked invalid
    assert pool.saved == []


async def test_block_page_records_blocked_and_backs_off_the_board(tmp_path: Path) -> None:
    page = FlowFakePage()
    page.body_text = "Let's do a quick security check"
    engine, pool = _engine(tmp_path, page)
    _connect(engine, "linkedin")
    request = _request(
        {"board": "linkedin", "easy_apply": True}, "https://www.linkedin.com/jobs/view/9"
    )

    outcome = await engine.apply(request)

    assert outcome.status is SubmissionStatus.BLOCKED
    assert engine.guard.blocked_until("linkedin") is not None
    again = await engine.apply(request)
    assert again.status is SubmissionStatus.BLOCKED and "backing off" in again.message
    assert len(pool.requests) == 1  # second attempt never opened the board


async def test_daily_cap_defers_without_browser(tmp_path: Path) -> None:
    engine, pool = _engine(tmp_path, FlowFakePage(), naukri=BoardSettings(daily_cap=1))
    _connect(engine, "naukri")
    engine.guard.record_attempt("naukri")
    outcome = await engine.apply(
        _request({"board": "naukri"}, "https://www.naukri.com/job-listings-2")
    )
    assert outcome.status is SubmissionStatus.DEFERRED
    assert pool.requests == []


def _linkedin_logged_in(page: FlowFakePage) -> None:
    page.present.add(LINKEDIN["logged_in"])


async def test_linkedin_easy_apply_defaults_to_review_even_in_submit_mode(tmp_path: Path) -> None:
    page = FlowFakePage()
    _linkedin_logged_in(page)
    page.present.add(LINKEDIN["apply_button"])

    def open_modal(p: FlowFakePage) -> None:
        p.present |= {LINKEDIN["modal"], LINKEDIN["next"]}
        p.fields = [field("Mobile phone number", "#phone", required=True)]

    def go_to_review(p: FlowFakePage) -> None:
        p.present.discard(LINKEDIN["next"])
        p.present.add(LINKEDIN["submit"])
        p.fields = [field("Resume", "#resume", input_type="file")]

    page.on_click[LINKEDIN["apply_button"]] = open_modal
    page.on_click[LINKEDIN["next"]] = go_to_review
    engine, pool = _engine(tmp_path, page)
    _connect(engine, "linkedin")

    outcome = await engine.apply(
        _request({"board": "linkedin", "easy_apply": True}, "https://www.linkedin.com/jobs/view/5")
    )

    assert outcome.status is SubmissionStatus.FILLED  # waited for you; you didn't submit
    assert LINKEDIN["submit"] not in page.clicked
    assert page.filled["#phone"] == "+1-555-0100"
    assert pool.requests == [("linkedin", False)]  # visible browser for review
    assert engine.guard.used_today("linkedin") == 1
    assert pool.saved == ["linkedin"]


async def test_linkedin_submit_override_submits_with_confirmation(tmp_path: Path) -> None:
    page = FlowFakePage()
    _linkedin_logged_in(page)
    page.present |= {LINKEDIN["apply_button"]}
    page.on_click[LINKEDIN["apply_button"]] = lambda p: p.present.update(
        {LINKEDIN["modal"], LINKEDIN["submit"]}
    )
    page.on_click[LINKEDIN["submit"]] = lambda p: p.present.add(LINKEDIN["success"])
    engine, pool = _engine(tmp_path, page, linkedin=BoardSettings(mode=BoardMode.SUBMIT))
    _connect(engine, "linkedin")
    outcome = await engine.apply(
        _request({"board": "linkedin"}, "https://www.linkedin.com/jobs/view/6", headless=True)
    )
    assert outcome.status is SubmissionStatus.SUBMITTED
    assert pool.requests == [("linkedin", True)]


async def test_linkedin_external_job_is_handed_over_to_company_site(tmp_path: Path) -> None:
    page = FlowFakePage()
    _linkedin_logged_in(page)
    page.present.add(LINKEDIN["external_apply"])
    page.attributes[(LINKEDIN["external_apply"], "href")] = "https://careers.acme.com/apply/1"

    def company_site(p: FlowFakePage, url: str) -> None:
        if "acme.com" in url:
            _company_form(p)

    page.on_goto = company_site
    engine, _ = _engine(tmp_path, page)
    _connect(engine, "linkedin")

    outcome = await engine.apply(
        _request({"board": "linkedin", "easy_apply": True}, "https://www.linkedin.com/jobs/view/7")
    )

    assert outcome.handovers == ["https://careers.acme.com/apply/1"]
    # the company site is not a job board, so the global submit mode applies there
    assert outcome.status is SubmissionStatus.SUBMITTED
    assert page.goto_calls[-1] == "https://careers.acme.com/apply/1"


async def test_naukri_chatbot_unknown_question_needs_answers(tmp_path: Path) -> None:
    page = FlowFakePage()
    page.present |= {NAUKRI["logged_in"], NAUKRI["apply_button"]}
    page.on_click[NAUKRI["apply_button"]] = lambda p: p.present.add(NAUKRI["chatbot"])
    page.chat_state = {
        "question": "Are you comfortable with night shifts?",
        "options": ["Yes", "No"],
        "count": 1,
    }
    engine, _ = _engine(tmp_path, page, naukri=BoardSettings(mode=BoardMode.SUBMIT))
    _connect(engine, "naukri")
    request = _request({"board": "naukri"}, "https://www.naukri.com/job-listings-3")

    outcome = await engine.apply(request)

    assert outcome.status is SubmissionStatus.NEEDS_ANSWERS
    assert engine.pending.get(request.job_id).questions[0].options == ["Yes", "No"]


async def test_naukri_review_mode_never_clicks_apply(tmp_path: Path) -> None:
    page = FlowFakePage()
    page.present |= {NAUKRI["logged_in"], NAUKRI["apply_button"]}
    engine, _ = _engine(tmp_path, page)
    _connect(engine, "naukri")
    outcome = await engine.apply(
        _request({"board": "naukri"}, "https://www.naukri.com/job-listings-4")
    )
    assert outcome.status is SubmissionStatus.FILLED
    assert NAUKRI["apply_button"] not in page.clicked


@pytest.mark.parametrize(
    ("status", "processing"),
    [
        (SubmissionStatus.SUBMITTED, ProcessingOutcome.SUBMITTED),
        (SubmissionStatus.UNCONFIRMED, ProcessingOutcome.FAILED),
        (SubmissionStatus.FAILED, ProcessingOutcome.FAILED),
        (SubmissionStatus.NEEDS_ANSWERS, ProcessingOutcome.SKIPPED),
        (SubmissionStatus.NEEDS_RECONNECT, ProcessingOutcome.SKIPPED),
        (SubmissionStatus.BLOCKED, ProcessingOutcome.SKIPPED),
        (SubmissionStatus.FILLED, ProcessingOutcome.SKIPPED),
    ],
)
def test_dispatch_outcome_mapping(status: SubmissionStatus, processing: ProcessingOutcome) -> None:
    class _Docs:
        folder = Path("docs")

    result = _to_dispatch_outcome(
        ApplyOutcome(status=status, message="m", portal=PortalType.GENERIC),
        _Docs(),  # type: ignore[arg-type]
    )
    assert result.outcome is processing
    assert result.submission_status is status
    assert result.reasons[0].startswith(status.value)
