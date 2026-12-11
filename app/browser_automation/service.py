"""Browser Automation Service: the single entrypoint every caller should use.

Orchestrates `PlaywrightManager`, `SessionStore`, `Navigator`,
`FormFiller`, `DocumentUploader`, and `ApplicationExecutor`, mirroring the
"one facade per subsystem" convention every prior sprint established
(`CareerProfileService`, `LLMService`, ..., `ApplicationPlanningService`).
"""

from pathlib import Path

from playwright.async_api import Page

from app.application_planning.models import ApplicationPackage, ApplicationPlan
from app.browser_automation.activity import ActivityEvent, ActivityLog, ActivitySubscription
from app.browser_automation.answers import AnswerMemory, RememberedAnswer, normalise_question
from app.browser_automation.auto_apply import ApplyOutcome, ApplyRequest, AutoApplyEngine
from app.browser_automation.board_sessions import BoardSessionInfo, ConnectStatus
from app.browser_automation.boards import BoardApplySettings
from app.browser_automation.exceptions import LoginError
from app.browser_automation.executor import ApplicationExecutor
from app.browser_automation.form_filler import FormFiller
from app.browser_automation.models import (
    FormFillOptions,
    FormFillResult,
    LoginCredentials,
    PortalType,
    SessionData,
    SubmissionResult,
    UploadResult,
)
from app.browser_automation.navigator import Navigator
from app.browser_automation.pending import PendingJob
from app.browser_automation.playwright_manager import PlaywrightManager
from app.browser_automation.portal import get_portal_adapter
from app.browser_automation.session import SessionStore
from app.browser_automation.uploader import DocumentUploader
from app.career_profile.models import CareerProfile
from app.job_discovery.models import DiscoveredJob

_LOGIN_EMAIL_SELECTOR = "input[type=email], input[name=username]"
_LOGIN_PASSWORD_SELECTOR = "input[type=password]"
_LOGIN_SUBMIT_SELECTOR = "button[type=submit]"


class BrowserAutomationService:
    def __init__(
        self,
        manager: PlaywrightManager | None = None,
        session_store: SessionStore | None = None,
        navigator: Navigator | None = None,
        form_filler: FormFiller | None = None,
        uploader: DocumentUploader | None = None,
        executor: ApplicationExecutor | None = None,
        *,
        board_settings: BoardApplySettings | None = None,
        data_dir: Path | str = Path("data/autopilot"),
        engine: AutoApplyEngine | None = None,
    ) -> None:
        self._board_settings = board_settings or BoardApplySettings()
        self._data_dir = Path(data_dir)
        self._engine = engine
        self._manager = manager or PlaywrightManager()
        self._session_store = session_store or SessionStore()
        self._navigator = navigator or Navigator()
        self._form_filler = form_filler or FormFiller()
        self._uploader = uploader or DocumentUploader()
        self._executor = executor or ApplicationExecutor(
            self._navigator, self._form_filler, self._uploader
        )

    async def login(
        self,
        portal: PortalType,
        account_key: str,
        credentials: LoginCredentials,
        login_url: str,
    ) -> SessionData:
        """Log in to `portal` and persist the resulting session for reuse.

        `credentials` is always supplied by the caller (env var, secrets
        manager, interactive prompt, ...) — nothing in this module ever
        embeds a real username/password.
        """
        context = await self._manager.new_context()
        page = await context.new_page()
        try:
            await self._navigator.open_job_page(page, login_url)
            await page.fill(_LOGIN_EMAIL_SELECTOR, credentials.username)
            await page.fill(_LOGIN_PASSWORD_SELECTOR, credentials.password.get_secret_value())
            async with page.expect_navigation():
                await page.click(_LOGIN_SUBMIT_SELECTOR)

            adapter = get_portal_adapter(portal)
            if not await adapter.is_logged_in(page):
                raise LoginError(f"Login to '{portal.value}' did not succeed.")

            return await self._session_store.save(portal, account_key, context)
        finally:
            await context.close()

    async def validate_session(self, portal: PortalType, account_key: str, page: Page) -> bool:
        """Whether a persisted session for `portal`/`account_key` is still usable.

        Returns `False` (rather than raising) when no session was ever
        saved; raises `SessionExpiredError` only once a session exists but
        has passed its TTL — see `SessionStore.validate()`.
        """
        session = self._session_store.load(portal, account_key)
        if session is None:
            return False
        adapter = get_portal_adapter(portal)
        return await self._session_store.validate(session, page, adapter)

    async def fill_application(
        self,
        portal: PortalType,
        page: Page,
        profile: CareerProfile,
        options: FormFillOptions | None = None,
    ) -> FormFillResult:
        adapter = get_portal_adapter(portal)
        return await self._form_filler.fill(page, adapter, profile, options)

    async def upload_documents(
        self, portal: PortalType, page: Page, package: ApplicationPackage
    ) -> list[UploadResult]:
        adapter = get_portal_adapter(portal)
        return await self._uploader.upload_all(page, adapter, package)

    async def submit_application(
        self,
        portal: PortalType,
        page: Page,
        package: ApplicationPackage,
        profile: CareerProfile,
        options: FormFillOptions | None = None,
        plan: ApplicationPlan | None = None,
        job: DiscoveredJob | None = None,
    ) -> SubmissionResult:
        """Run the full navigate -> fill -> upload -> submit flow for one job.

        `plan` and `job` are optional context only (surfaced in the
        result's `metadata`, e.g. the plan's priority or the job's
        location) — everything required to actually submit lives in
        `package` and `profile`.
        """
        adapter = get_portal_adapter(portal)
        result = await self._executor.execute(page, adapter, package, profile, options)
        if plan is not None:
            result.metadata["priority"] = plan.priority.value
            result.metadata["match_score"] = plan.match_score
        if job is not None:
            result.metadata["job_location"] = job.location
        return result

    # ------------------------------------------------------------------
    # Job boards, answer memory, activity (auto-apply engine)
    # ------------------------------------------------------------------
    @classmethod
    def for_boards(
        cls, board_settings: BoardApplySettings, data_dir: Path | str
    ) -> "BrowserAutomationService":
        """A service for the board/session/answer/activity APIs only.

        All state lives on disk (plus a per-process activity bus and connect
        status), so the web API can build one of these from the autopilot
        config without reaching into the running dispatcher.
        """
        return cls(board_settings=board_settings, data_dir=data_dir)

    @property
    def engine(self) -> AutoApplyEngine:
        if self._engine is None:
            self._engine = AutoApplyEngine(self._board_settings, self._data_dir)
        return self._engine

    async def apply_with_flow(self, request: ApplyRequest) -> ApplyOutcome:
        """One job through the multi-step flow engine (boards, Workday, generic)."""
        return await self.engine.apply(request)

    async def connect_board(
        self, board: str, *, url: str | None = None, timeout_seconds: float | None = None
    ) -> ConnectStatus:
        """Open a visible browser, wait for you to log in, save the session (awaits)."""
        return await self.engine.sessions.connect(
            board,
            url=url,
            timeout_seconds=timeout_seconds or self._board_settings.connect_timeout_seconds,
        )

    def start_connect(
        self, board: str, *, url: str | None = None, timeout_seconds: float | None = None
    ) -> ConnectStatus:
        """Start `connect_board` in the background; poll `connect_status()`."""
        return self.engine.sessions.start_connect(
            board,
            url=url,
            timeout_seconds=timeout_seconds or self._board_settings.connect_timeout_seconds,
        )

    def connect_status(self, board: str, *, url: str | None = None) -> ConnectStatus:
        return self.engine.sessions.connect_status(board, url=url)

    def disconnect_board(self, board: str, *, url: str | None = None) -> bool:
        return self.engine.sessions.disconnect(board, url=url)

    async def list_sessions(self, check_online: bool = False) -> list[BoardSessionInfo]:
        """Every board's session; `check_online` opens each board headless to verify."""
        return await self.engine.sessions.list_sessions(check_online=check_online)

    def pending_jobs(self) -> list[PendingJob]:
        """Jobs waiting on you: needs_answers / needs_reconnect / blocked / deferred."""
        return self.engine.pending.all()

    def pending_questions(self) -> list[PendingJob]:
        """Only the jobs with unanswered required questions (and those questions)."""
        return self.engine.pending.with_questions()

    def submit_answers(self, job_id: str, answers: dict[str, str]) -> PendingJob | None:
        """Store your answers (question label -> answer) in answer memory.

        Answers apply to every job that asked the same question. Returns the
        job's updated entry; once its `questions` list is empty the job is
        ready for `AutopilotDispatcher.retry_pending()`.
        """
        entry = self.engine.pending.get(job_id)
        options_by_key = {q.key: q.options for q in entry.questions} if entry else {}
        for question, answer in answers.items():
            if not answer.strip():
                continue
            self.remember_answer(question, answer, options_by_key.get(normalise_question(question)))
        return self.engine.pending.get(job_id)

    def remember_answer(self, question: str, answer: str, options: list[str] | None = None) -> None:
        self.engine.memory.remember(question, answer, options)
        self.engine.pending.resolve_question_everywhere(question)

    def remembered_answers(self) -> dict[str, RememberedAnswer]:
        return self.engine.memory.all()

    def forget_answer(self, question: str) -> bool:
        return self.engine.memory.forget(question)

    @property
    def answer_memory(self) -> AnswerMemory:
        return self.engine.memory

    @property
    def activity(self) -> ActivityLog:
        return self.engine.activity

    def subscribe_activity(self, maxsize: int = 1000) -> ActivitySubscription:
        """Async iterator of live `ActivityEvent`s; use `async with` to unsubscribe."""
        return self.engine.activity.subscribe(maxsize)

    def recent_activity(self, limit: int = 100, job_id: str | None = None) -> list[ActivityEvent]:
        return self.engine.activity.recent(limit, job_id)

    def board_usage(self) -> dict[str, dict[str, object]]:
        """Per board: applications today, daily cap, remaining, back-off end."""
        guard = self.engine.guard
        usage: dict[str, dict[str, object]] = {}
        for board in ("linkedin", "naukri", "indeed", "foundit", "glassdoor", "workday"):
            until = guard.blocked_until(board)
            usage[board] = {
                "used_today": guard.used_today(board),
                "daily_cap": self._board_settings.daily_cap(board),
                "remaining_today": guard.remaining_today(board),
                "blocked_until": until.isoformat() if until else None,
                "mode": (self._board_settings.mode_for(board) or "global"),
            }
        return usage

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.close()
