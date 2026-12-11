"""`AutopilotDispatcher`: takes one job the planner approved all the way
through, in whichever `RunMode` is configured.

    blueprint (per job) -> resume + cover letter (Sprint 9 package builder)
        -> save MD/HTML/PDF -> [dry_run: stop] | [review | submit: browser]

It returns the same `DispatchOutcome` as Sprint 11's `JobDispatcher`, so the
result lands in the same `ProcessedJob` ledger. Unlike `JobDispatcher`, it
picks the portal per job and works out the real application URL.

Routing (`app.browser_automation.routing.route_job`): Greenhouse/Lever/Ashby
jobs from the company-board providers keep the original single-form path.
Everything else - LinkedIn Easy Apply, Naukri, Indeed, Foundit, Workday,
external apply links and unknown company sites - goes through the
multi-step flow engine (`AutoApplyEngine`) with per-board safety limits,
answer memory, pending questions and the live activity log.

`apply_job()`, `apply_jobs()` and `retry_pending()` apply directly (outside
a discovery run) and write the ledger themselves; a job already recorded
as submitted is never applied to again.
"""

import asyncio
import contextlib
import time
from datetime import UTC, datetime
from typing import Protocol

from loguru import logger
from playwright.async_api import Page

from app.application_planning.models import ApplicationPackage
from app.application_planning.service import ApplicationPlanningService
from app.autopilot.blueprint import BlueprintBuilder
from app.autopilot.config import AutopilotConfig, RunMode
from app.autopilot.documents import AutopilotUploader, DocumentRenderer, RenderedDocuments
from app.autopilot.portals import TolerantNavigator, detect_portal, resolve_application_url
from app.browser_automation.answers import LLMAnswerProvider, ScreeningQuestion
from app.browser_automation.auto_apply import ApplyOutcome, ApplyRequest, AutoApplyEngine
from app.browser_automation.browser import BrowserSession
from app.browser_automation.executor import ApplicationExecutor
from app.browser_automation.models import (
    BrowserConfig,
    FormFieldType,
    PortalType,
    SubmissionStatus,
)
from app.browser_automation.pending import PendingJob
from app.browser_automation.playwright_manager import PlaywrightManager
from app.browser_automation.portal import get_portal_adapter
from app.browser_automation.routing import Route, route_job
from app.browser_automation.service import BrowserAutomationService
from app.career_profile.models import CareerProfile
from app.intelligence.models import ResumeBlueprint
from app.job_discovery.deduplication import content_hash
from app.job_discovery.models import DiscoveredJob
from app.job_monitoring.history import MonitoringHistoryStore
from app.job_monitoring.models import DispatchOutcome, ProcessedJob, ProcessingOutcome

_REVIEW_POLL_SECONDS = 3.0


class PageFactory(Protocol):
    async def new_page(self) -> Page: ...

    async def close(self) -> None: ...


class BrowserRunner:
    """Lazily starts one Chromium + context and reuses it across jobs."""

    def __init__(self, config: BrowserConfig) -> None:
        self._manager = PlaywrightManager(config)
        self._session = BrowserSession(self._manager)

    async def new_page(self) -> Page:
        return await self._session.new_page()

    async def close(self) -> None:
        await self._session.close()
        await self._manager.stop()


class AutopilotDispatcher:
    def __init__(
        self,
        config: AutopilotConfig,
        planning_service: ApplicationPlanningService,
        renderer: DocumentRenderer,
        *,
        uploader: AutopilotUploader | None = None,
        browser_service: BrowserAutomationService | None = None,
        pages: PageFactory | None = None,
        blueprint_builder: BlueprintBuilder | None = None,
    ) -> None:
        self._config = config
        self._planning_service = planning_service
        self._renderer = renderer
        self._blueprints = blueprint_builder or BlueprintBuilder()
        self._uploader = uploader or AutopilotUploader(config.resume_file)
        self._navigator = TolerantNavigator()
        self._browser_service = browser_service or BrowserAutomationService(
            navigator=self._navigator,
            uploader=self._uploader,
            executor=ApplicationExecutor(
                self._navigator,
                uploader=self._uploader,
                screenshot_dir=config.data_dir / "screenshots",
            ),
            board_settings=config.boards,
            data_dir=config.data_dir,
            engine=AutoApplyEngine(
                config.boards,
                config.data_dir,
                ai=_LazyLLMAnswers() if config.enhance_with_llm else None,
            ),
        )
        self._pages = pages
        self._browser_lock = asyncio.Lock()

    async def dispatch(
        self,
        job: DiscoveredJob,
        profile: CareerProfile,
        blueprint: ResumeBlueprint | None = None,
    ) -> DispatchOutcome:
        mode = self._config.mode
        route = route_job(job, generic_sites=self._config.boards.generic_sites)
        portal = detect_portal(job)
        # Original path: Greenhouse/Lever/Ashby postings straight from their boards.
        legacy = portal is not None and route is not None and route.portal is portal
        if mode is not RunMode.DRY_RUN and route is None:
            return DispatchOutcome(
                outcome=ProcessingOutcome.SKIPPED,
                reasons=["No browser adapter for this job's portal; apply manually."],
                application_url=job.source_url,
            )

        job_id = content_hash(job)
        application_url = resolve_application_url(job) if legacy or route is None else route.url
        apply_job = job.model_copy(update={"source_url": application_url})
        blueprint = blueprint or self._blueprints.build(job, profile)

        try:
            package = await self._planning_service.build_application_package(
                apply_job, profile, blueprint, job_id=job_id
            )
            package = self._renderer.polish(package)
            docs = await self._renderer.render(package, job)
        except Exception as exc:
            logger.bind(company=job.company).error("Document generation failed: {}", exc)
            return DispatchOutcome(
                outcome=ProcessingOutcome.FAILED,
                error_message=f"Document generation failed: {exc}",
                application_url=application_url,
            )

        if mode is RunMode.DRY_RUN:
            return DispatchOutcome(
                outcome=ProcessingOutcome.SKIPPED,
                reasons=[f"Dry run: documents saved to {docs.folder}"],
                application_url=application_url,
            )

        assert route is not None
        if not legacy:
            return await self._apply_with_flow(route, job, job_id, package, profile, docs)
        assert portal is not None
        async with self._browser_lock:
            pages = self._pages or self._start_browser()
            page = await pages.new_page()
            self._uploader.current = docs
            try:
                if mode is RunMode.SUBMIT:
                    return await self._submit(portal, page, package, profile, job)
                return await self._review(portal, page, package, profile, docs)
            finally:
                self._uploader.current = None
                with contextlib.suppress(Exception):
                    await page.close()

    async def close(self) -> None:
        if self._pages is not None:
            await self._pages.close()
            self._pages = None
        await self._browser_service.close()

    @property
    def browser_service(self) -> BrowserAutomationService:
        """Sessions, pending questions, answer memory and the activity bus."""
        return self._browser_service

    # --- direct apply (web API / CLI), outside a discovery run -------------
    async def apply_job(
        self, job: DiscoveredJob, profile: CareerProfile, *, force: bool = False
    ) -> DispatchOutcome:
        """Apply to one job now and record it in the ledger.

        Refuses a job the ledger already shows as submitted (unless `force`).
        """
        history = MonitoringHistoryStore(self._config.history_path)
        if not force and _already_submitted(history, job):
            return DispatchOutcome(
                outcome=ProcessingOutcome.DUPLICATE,
                reasons=["Already applied to this job (ledger)."],
                application_url=job.source_url,
            )
        outcome = await self.dispatch(job, profile)
        history.append(
            ProcessedJob(
                content_hash=content_hash(job),
                source_url=job.source_url,
                company=job.company,
                title=job.title,
                outcome=outcome.outcome,
                processed_at=datetime.now(UTC),
                submission_status=outcome.submission_status,
                detail="; ".join(filter(None, [outcome.error_message, *outcome.reasons])) or None,
            )
        )
        return outcome

    async def apply_jobs(
        self, jobs: list[DiscoveredJob], profile: CareerProfile
    ) -> list[tuple[DiscoveredJob, DispatchOutcome]]:
        """Apply to each job in turn (one at a time; board limits still apply)."""
        return [(job, await self.apply_job(job, profile)) for job in jobs]

    def pending_ready(self, entry: PendingJob) -> bool:
        """Whether the reason a pending job stopped has been cleared."""
        engine = self._browser_service.engine
        if entry.status == SubmissionStatus.NEEDS_ANSWERS:
            return not entry.questions
        if entry.status == SubmissionStatus.NEEDS_RECONNECT:
            route = route_job(entry.job, generic_sites=self._config.boards.generic_sites)
            key = route.session_board if route else None
            return key is None or engine.sessions.has_session(key)
        return engine.guard.check(entry.board) is None

    async def retry_pending(
        self, profile: CareerProfile, *, job_ids: list[str] | None = None, force: bool = False
    ) -> list[tuple[PendingJob, DispatchOutcome]]:
        """Re-run pending jobs whose blocker is cleared (answers given, reconnected,
        back-off over, new day). `force` retries even if not cleared."""
        results = []
        for entry in self._browser_service.pending_jobs():
            if job_ids is not None and entry.job_id not in job_ids:
                continue
            if not force and not self.pending_ready(entry):
                continue
            outcome = await self.apply_job(entry.job, profile)
            if outcome.outcome is ProcessingOutcome.DUPLICATE:
                self._browser_service.engine.pending.remove(entry.job_id)
            results.append((entry, outcome))
        return results

    async def _apply_with_flow(
        self,
        route: Route,
        job: DiscoveredJob,
        job_id: str,
        package: ApplicationPackage,
        profile: CareerProfile,
        docs: RenderedDocuments,
    ) -> DispatchOutcome:
        uploader = self._uploader

        async def upload(page: Page, selector: str, kind: FormFieldType) -> bool:
            if kind is FormFieldType.RESUME_UPLOAD:
                return (await uploader.upload_resume(page, package, selector)).uploaded
            return (await uploader.upload_cover_letter(page, package, selector)).uploaded

        request = ApplyRequest(
            job_id=job_id,
            job=job,
            route=route,
            profile=profile,
            options=self._config.form_answers,
            global_submit=self._config.mode is RunMode.SUBMIT,
            resume_path=self._config.resume_file or docs.resume_pdf,
            cover_letter_path=docs.cover_letter_pdf,
            upload_fn=upload,
            review_timeout_seconds=self._config.review_timeout_seconds,
            headless=self._config.headless and self._config.mode is RunMode.SUBMIT,
        )
        async with self._browser_lock:
            uploader.current = docs
            try:
                outcome = await self._browser_service.apply_with_flow(request)
            finally:
                uploader.current = None
        return _to_dispatch_outcome(outcome, docs)

    def _start_browser(self) -> PageFactory:
        headless = self._config.headless and self._config.mode is not RunMode.REVIEW
        self._pages = BrowserRunner(BrowserConfig(headless=headless))
        return self._pages

    async def _submit(
        self,
        portal: PortalType,
        page: Page,
        package: ApplicationPackage,
        profile: CareerProfile,
        job: DiscoveredJob,
    ) -> DispatchOutcome:
        result = await self._browser_service.submit_application(
            portal, page, package, profile, options=self._config.form_answers, job=job
        )
        unanswered = result.metadata.get("unsupported_questions") or []
        reasons = [f"Unanswered question: {q.get('label')}" for q in unanswered]
        if result.screenshot_path:
            reasons.append(f"Screenshot: {result.screenshot_path}")
        return DispatchOutcome(
            outcome=(
                ProcessingOutcome.FAILED
                if result.status is SubmissionStatus.FAILED
                else ProcessingOutcome.SUBMITTED
            ),
            submission_status=result.status,
            application_url=result.application_url,
            error_message=result.error_message,
            reasons=reasons,
        )

    async def _review(
        self,
        portal: PortalType,
        page: Page,
        package: ApplicationPackage,
        profile: CareerProfile,
        docs: RenderedDocuments,
    ) -> DispatchOutcome:
        """Pre-fill the form, then hand control to the human to check and submit."""
        adapter = get_portal_adapter(portal)
        try:
            await self._navigator.open_job_page(page, package.application_url)
            await self._navigator.click_apply(page, adapter)
            fill = await self._browser_service.fill_application(
                portal, page, profile, self._config.form_answers
            )
            await self._browser_service.upload_documents(portal, page, package)
        except Exception as exc:
            logger.warning("Auto-fill incomplete ({}); finish the form by hand.", exc)
            fill = None

        logger.info(
            "REVIEW: '{}' at {} is open in the browser. Check every field, answer any "
            "remaining questions, and click Submit. Documents: {}. Waiting up to {}s.",
            package.title,
            package.company,
            docs.folder,
            self._config.review_timeout_seconds,
        )
        deadline = time.monotonic() + self._config.review_timeout_seconds
        while time.monotonic() < deadline:
            try:
                if await adapter.detect_success(page):
                    return DispatchOutcome(
                        outcome=ProcessingOutcome.SUBMITTED,
                        submission_status=(
                            SubmissionStatus.SUBMITTED
                            if fill is not None and fill.is_complete
                            else SubmissionStatus.PARTIAL
                        ),
                        application_url=page.url,
                        reasons=["Submitted by you during review."],
                    )
            except Exception:
                break  # page/browser was closed by the user
            await asyncio.sleep(_REVIEW_POLL_SECONDS)

        return DispatchOutcome(
            outcome=ProcessingOutcome.SKIPPED,
            application_url=package.application_url,
            reasons=[
                "Review ended without a confirmed submission. If you did submit, "
                f"nothing else is needed; documents are in {docs.folder}."
            ],
        )


_SUBMITTED_OUTCOMES = {SubmissionStatus.SUBMITTED}
_FAILED_OUTCOMES = {SubmissionStatus.FAILED, SubmissionStatus.UNCONFIRMED}


def _to_dispatch_outcome(outcome: ApplyOutcome, docs: RenderedDocuments) -> DispatchOutcome:
    """Map an engine outcome onto the ledger's `ProcessingOutcome`.

    `submitted` -> SUBMITTED; `failed`/`unconfirmed` -> FAILED; everything
    else (filled, needs_answers, needs_reconnect, blocked, deferred,
    already_applied) -> SKIPPED, with `submission_status` carrying the detail.
    """
    if outcome.status in _SUBMITTED_OUTCOMES:
        processing = ProcessingOutcome.SUBMITTED
    elif outcome.status in _FAILED_OUTCOMES:
        processing = ProcessingOutcome.FAILED
    else:
        processing = ProcessingOutcome.SKIPPED
    reasons = [
        f"{outcome.status.value}: {outcome.message}" if outcome.message else outcome.status.value
    ]
    reasons += [f"Unanswered question: {q.label}" for q in outcome.unanswered]
    if outcome.answered:
        sources: dict[str, int] = {}
        for answer in outcome.answered:
            sources[answer.source.value] = sources.get(answer.source.value, 0) + 1
        reasons.append(
            "Answers: " + ", ".join(f"{n} from {source}" for source, n in sorted(sources.items()))
        )
    if outcome.handovers:
        reasons.append("Continued on: " + " -> ".join(outcome.handovers))
    if outcome.screenshot_path:
        reasons.append(f"Screenshot: {outcome.screenshot_path}")
    reasons.append(f"Documents: {docs.folder}")
    return DispatchOutcome(
        outcome=processing,
        submission_status=outcome.status,
        application_url=outcome.application_url,
        error_message=outcome.message if processing is ProcessingOutcome.FAILED else None,
        reasons=reasons,
    )


def _already_submitted(history: MonitoringHistoryStore, job: DiscoveredJob) -> bool:
    key = content_hash(job)
    url = job.source_url.strip().lower()
    return any(
        (item.content_hash == key or item.source_url.strip().lower() == url)
        and item.outcome is ProcessingOutcome.SUBMITTED
        for item in history.load_all()
    )


class _LazyLLMAnswers:
    """Builds `LLMService` on first use; answers nothing when no API key is set."""

    def __init__(self) -> None:
        self._provider: LLMAnswerProvider | None = None
        self._disabled = False

    async def answer(self, question: ScreeningQuestion, facts: str) -> tuple[str, float] | None:
        if self._disabled:
            return None
        if self._provider is None:
            try:
                from app.llm.service import LLMService

                llm = LLMService()
                if not llm.provider.config.is_configured:
                    self._disabled = True
                    return None
                self._provider = LLMAnswerProvider(llm)
            except Exception as exc:
                logger.info("AI answers disabled: {}", exc)
                self._disabled = True
                return None
        return await self._provider.answer(question, facts)
