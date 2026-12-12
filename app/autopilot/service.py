"""`AutopilotService`: search for jobs and apply to them, end to end.

One run (`run_once`) is:

    1. Discover  - poll every configured company board and board search
                   (Sprint 7 providers, via Sprint 11's `JobMonitor`, which
                   also drops already-processed jobs and applies your
                   filters), then merge copies of one job listed on several
                   boards (`crossboard.py`).
    2. Decide    - score every new job against your profile and decide
                   APPLY/SKIP (Sprint 9 `ApplicationPlanningService`).
    3. Prioritize- keep the best `max_applications_per_run` APPLY jobs; the
                   rest are left untouched for the next run.
    4. Apply     - for each one: tailored resume + cover letter, saved to
                   disk, then dry run / review / submit (`AutopilotDispatcher`).
    5. Record    - every outcome goes to the JSON-Lines ledger, so the same
                   job is never processed twice, even across restarts.

`start()`/`stop()` repeat this every `polling_interval_minutes` using
Sprint 11's `MonitoringScheduler`.
"""

import asyncio
import contextlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from app.application_planning.decision import DecisionEngine
from app.application_planning.models import ApplicationDecision
from app.application_planning.package_builder import ApplicationPackageBuilder
from app.application_planning.planner import ApplicationPlanner
from app.application_planning.service import ApplicationPlanningService
from app.autopilot.catalog import (
    NO_DESCRIPTION_REASON,
    CatalogEntry,
    JobCatalog,
    MissingDescriptionError,
    entry_from_job,
    has_description,
)
from app.autopilot.config import AutopilotConfig, RunMode
from app.autopilot.crossboard import dedupe_across_boards
from app.autopilot.dispatcher import AutopilotDispatcher
from app.autopilot.documents import DocumentRenderer
from app.autopilot.portals import BoardStampingProvider
from app.autopilot.profile_check import (
    ProfileNotReadyError,
    require_real_profile,
    sample_data_problems,
)
from app.autopilot.profile_file import load_profile
from app.autopilot.targeting import build_title_rule
from app.career_profile.models import CareerProfile
from app.cover_letter.service import CoverLetterGenerationService
from app.job_discovery import providers as _providers  # noqa: F401  (registers providers)
from app.job_discovery.models import DiscoveredJob
from app.job_discovery.providers.base import BaseJobProvider, get_provider_class
from app.job_discovery.providers.search_base import ResilientJobProvider
from app.job_monitoring.deduplication import DuplicateDetector
from app.job_monitoring.filters import MonitoringJobFilter
from app.job_monitoring.history import MonitoringHistoryStore
from app.job_monitoring.models import (
    MonitoringConfig,
    ProcessedJob,
    ProcessingOutcome,
    ScanBatch,
)
from app.job_monitoring.monitor import JobMonitor
from app.job_monitoring.scheduler import MonitoringScheduler
from app.job_monitoring.watcher import PortalWatcher
from app.llm.service import LLMService
from app.resume.service import ResumeGenerationService


class JobPreview(BaseModel):
    title: str
    company: str
    location: str | None
    url: str
    score: float
    decision: ApplicationDecision
    reasons: list[str] = Field(default_factory=list)


class RunReport(BaseModel):
    mode: RunMode
    started_at: datetime
    ended_at: datetime | None = None
    jobs_discovered: int = 0
    jobs_duplicate: int = 0
    jobs_filtered_out: int = 0
    jobs_matched: int = 0
    jobs_skipped_by_score: int = 0
    jobs_deferred_by_cap: int = 0
    jobs_submitted: int = 0
    jobs_prepared: int = 0
    jobs_failed: int = 0
    results: list[ProcessedJob] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class AutopilotService:
    def __init__(
        self,
        config: AutopilotConfig,
        profile: CareerProfile,
        *,
        providers: list[BaseJobProvider] | None = None,
        planning_service: ApplicationPlanningService | None = None,
        dispatcher: AutopilotDispatcher | None = None,
        llm_service: LLMService | None = None,
    ) -> None:
        self.config = config
        self.profile = profile
        self._monitoring_config = MonitoringConfig(
            query=config.query,
            filter_criteria=config.filters,
            polling_interval_seconds=config.polling_interval_minutes * 60,
            auto_dispatch=False,
        )
        self._deduplicator = DuplicateDetector(history=MonitoringHistoryStore(config.history_path))
        providers = providers if providers is not None else _build_providers(config)
        self._monitor = JobMonitor(
            [PortalWatcher(BoardStampingProvider(p)) for p in providers],
            self._deduplicator,
            MonitoringJobFilter(
                custom_rules=[build_title_rule(config.target_roles, config.exclude_title_keywords)]
            ),
        )

        if planning_service is None or dispatcher is None:
            llm = llm_service or LLMService()
            enhance = config.enhance_with_llm and llm.provider.config.is_configured
            if config.enhance_with_llm and not enhance:
                logger.warning(
                    "No LLM API key configured; documents will be generated from templates "
                    "only. Set ANTHROPIC_API_KEY in .env for tailored wording."
                )
            resume_service = ResumeGenerationService(llm)
            cover_letter_service = CoverLetterGenerationService(llm)
            planning_service = planning_service or ApplicationPlanningService(
                planner=ApplicationPlanner(decision_engine=DecisionEngine(config.thresholds)),
                package_builder=ApplicationPackageBuilder(
                    resume_service, cover_letter_service, enhance_with_llm=enhance
                ),
            )
            dispatcher = dispatcher or AutopilotDispatcher(
                config,
                planning_service,
                DocumentRenderer(
                    resume_service,
                    cover_letter_service,
                    config.applications_dir,
                    ats_settings=config.ats,
                    profile=profile,
                    llm_service=llm,
                    use_llm=enhance,
                ),
            )
        self._planning = planning_service
        self._dispatcher = dispatcher
        self._run_lock = asyncio.Lock()
        self._scheduler = MonitoringScheduler(
            self._scheduled_run, self._monitoring_config.polling_interval_seconds
        )
        self.last_report: RunReport | None = None
        self.catalog = JobCatalog(config.data_dir, config.history_path, config.applications_dir)
        self._apply_queue: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()
        self._apply_worker: asyncio.Task[None] | None = None
        self._queued_ids: set[str] = set()
        self._background: set[asyncio.Task[Any]] = set()

    @classmethod
    def from_config_file(cls, path: Path | str, mode: RunMode | None = None) -> "AutopilotService":
        config = AutopilotConfig.load(path)
        if mode is not None:
            config = config.model_copy(update={"mode": mode})
        return cls(config, load_profile(config.profile_path))

    @property
    def is_running(self) -> bool:
        return self._scheduler.is_running

    @property
    def is_busy(self) -> bool:
        return self._run_lock.locked()

    async def preview(self) -> list[JobPreview]:
        """Discover + score only. Generates nothing and records nothing."""
        batch = await self._scan()
        previews = []
        for job in batch.matched_jobs:
            evaluated = self._planning.evaluate_job(
                job, self.profile, preferences=self.config.preferences
            )
            previews.append(
                JobPreview(
                    title=job.title,
                    company=job.company,
                    location=job.location,
                    url=job.source_url,
                    score=evaluated.evaluation.match_score,
                    decision=evaluated.decision,
                    reasons=evaluated.reasons,
                )
            )
        return sorted(previews, key=lambda p: p.score, reverse=True)

    async def run_once(self) -> RunReport:
        async with self._run_lock:
            report = RunReport(mode=self.config.mode, started_at=datetime.now(UTC))
            try:
                await self._run(report)
            except Exception as exc:
                logger.exception("Autopilot run failed")
                report.errors.append(str(exc))
            report.ended_at = datetime.now(UTC)
            self.last_report = report
            logger.info(
                "Autopilot run ({}): {} discovered, {} new matches, {} submitted, "
                "{} prepared, {} failed, {} below threshold, {} deferred to next run.",
                report.mode.value,
                report.jobs_discovered,
                report.jobs_matched,
                report.jobs_submitted,
                report.jobs_prepared,
                report.jobs_failed,
                report.jobs_skipped_by_score,
                report.jobs_deferred_by_cap,
            )
            return report

    async def start(self) -> None:
        await self._scheduler.start()

    async def stop(self) -> None:
        await self._scheduler.stop()

    async def close(self) -> None:
        await self.stop()
        if self._apply_worker is not None:
            self._apply_worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._apply_worker
            self._apply_worker = None
        for task in list(self._background):
            task.cancel()
        await self._dispatcher.close()

    # ------------------------------------------------------------------ dashboard
    @property
    def dispatcher(self) -> AutopilotDispatcher:
        return self._dispatcher

    @property
    def browser(self) -> Any:
        """Sessions, pending questions, answer memory and the live activity bus."""
        return self._dispatcher.browser_service

    @property
    def queued_job_ids(self) -> set[str]:
        return set(self._queued_ids)

    async def refresh_catalog(self) -> dict[str, int]:
        """Discover and score jobs from every source and store them in the catalog.

        Nothing is generated, applied to or written to the ledger: the jobs wait
        on the dashboard until you press Apply (or a scheduled run takes them).
        """
        batch = await self._scan()
        entries = [self._catalog_entry(job) for job in batch.matched_jobs]
        found, added = self.catalog.upsert(entries)
        return {
            "discovered": batch.jobs_discovered,
            "filtered_out": batch.jobs_filtered_out,
            "already_seen": batch.jobs_duplicate,
            "found": found,
            "new": added,
        }

    def _catalog_entry(self, job: DiscoveredJob) -> CatalogEntry:
        """Score a job for the catalog. Without a description its fit can't be
        judged, so it is never marked APPLY until the description is fetched."""
        evaluated = self._planning.evaluate_job(
            job, self.profile, preferences=self.config.preferences
        )
        decision = getattr(evaluated.decision, "value", str(evaluated.decision))
        reasons = list(evaluated.reasons)
        if not has_description(job):
            decision = "review"
            reasons.insert(0, NO_DESCRIPTION_REASON)
        return entry_from_job(
            job, score=evaluated.evaluation.match_score, decision=decision, reasons=reasons
        )

    async def _ensure_description(self, job_id: str) -> DiscoveredJob:
        """The catalog job, with its description fetched again if it was missing."""
        entry = self.catalog.get(job_id)
        if entry is None:
            raise KeyError(job_id)
        job = entry.discovered_job()
        if has_description(job):
            return job
        fetched = None
        if entry.board == "linkedin":
            from app.job_discovery.providers.linkedin import refetch_description

            fetched = await refetch_description(job)
        if fetched is None or not has_description(fetched):
            self.catalog.upsert([self._catalog_entry(job)])  # never left marked APPLY
            raise MissingDescriptionError(
                f"{entry.board.title()} didn't send the description for this job, so the "
                "resume can't be matched to it. Try again in a few minutes."
            )
        self.catalog.upsert([self._catalog_entry(fetched)])
        return fetched

    def queue_applications(self, job_ids: list[str], *, force: bool = False) -> int:
        """Queue catalog jobs for applying, one at a time in the background."""
        queued = 0
        for job_id in job_ids:
            if job_id in self._queued_ids or self.catalog.get(job_id) is None:
                continue
            self._queued_ids.add(job_id)
            self.catalog.set_status(job_id, "queued")
            self._apply_queue.put_nowait((job_id, force))
            queued += 1
        if queued and (self._apply_worker is None or self._apply_worker.done()):
            self._apply_worker = asyncio.create_task(self._apply_loop())
        return queued

    def queue_top_matches(self) -> int:
        """'Apply to all': the best APPLY-decision jobs not yet handled, up to the run cap."""
        rows = [
            r
            for r in self.catalog.list()
            if r["decision"] == ApplicationDecision.APPLY.value
            and r["status"] in ("new", "prepared")
        ]
        rows.sort(key=lambda r: r["score"], reverse=True)
        return self.queue_applications(
            [r["id"] for r in rows[: self.config.max_applications_per_run]]
        )

    async def _apply_loop(self) -> None:
        while not self._apply_queue.empty():
            job_id, force = await self._apply_queue.get()
            try:
                await self._apply_catalog_job(job_id, force=force)
            except Exception as exc:  # noqa: BLE001 - one job must not stop the queue
                logger.exception("Applying to {} failed", job_id)
                self.catalog.set_status(job_id, "failed", str(exc))
            finally:
                self._queued_ids.discard(job_id)

    async def _apply_catalog_job(self, job_id: str, *, force: bool = False) -> None:
        entry = self.catalog.get(job_id)
        if entry is None:
            return
        activity = self.browser.activity
        board = entry.board
        try:
            require_real_profile(self.profile)
            job = await self._ensure_description(job_id)
        except (MissingDescriptionError, ProfileNotReadyError) as exc:
            self.catalog.set_status(job_id, "deferred", str(exc))
            await activity.emit(job_id, "deferred", str(exc), board=board)
            return
        self.catalog.set_status(job_id, "applying")
        await activity.emit(
            job_id,
            "started",
            f"{job.title} at {job.company}: tailoring documents ({self.config.mode.value})",
            board=board,
            data={"title": job.title, "company": job.company},
        )
        async with self._run_lock:
            outcome = await self._dispatcher.apply_job(job, self.profile, force=force)
        status = getattr(outcome.submission_status, "value", None) or outcome.outcome.value
        if outcome.outcome is ProcessingOutcome.SKIPPED and self.config.mode is RunMode.DRY_RUN:
            status = "prepared"
        elif outcome.outcome is ProcessingOutcome.DUPLICATE:
            status = "submitted"
        detail = "; ".join(filter(None, [outcome.error_message, *outcome.reasons])) or None
        self.catalog.set_status(
            job_id, None if status in ("submitted", "prepared") else status, detail
        )
        await activity.emit(
            job_id,
            status,
            detail or status.replace("_", " "),
            board=board,
            status=status,
            data={"title": job.title, "company": job.company},
        )

    async def tailor_catalog_job(self, job_id: str) -> dict[str, Any]:
        """Generate (or regenerate) the tailored resume, cover letter and ATS report
        for one catalog job without applying."""
        require_real_profile(self.profile)
        job = await self._ensure_description(job_id)
        blueprint = self._dispatcher._blueprints.build(job, self.profile)
        package = await self._planning.build_application_package(
            job, self.profile, blueprint, job_id=job_id
        )
        package = self._dispatcher._renderer.polish(package)
        docs = await self._dispatcher._renderer.render(package, job)
        return {"folder": str(docs.folder), "ats": docs.ats}

    async def retry_pending(self, job_ids: list[str] | None = None) -> int:
        async with self._run_lock:
            results = await self._dispatcher.retry_pending(self.profile, job_ids=job_ids)
        for entry, outcome in results:
            status = getattr(outcome.submission_status, "value", None) or outcome.outcome.value
            self.catalog.set_status(entry.job_id, None if status == "submitted" else status, None)
        return len(results)

    def spawn(self, coro: Any) -> asyncio.Task[Any]:
        """Run a coroutine in the background, keeping a reference so it isn't collected."""
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def history(self, limit: int = 50) -> list[ProcessedJob]:
        return MonitoringHistoryStore(self.config.history_path).recent(limit)

    async def _run(self, report: RunReport) -> None:
        batch = await self._scan()
        report.jobs_discovered = batch.jobs_discovered
        report.jobs_duplicate = batch.jobs_duplicate
        report.jobs_filtered_out = batch.jobs_filtered_out
        report.jobs_matched = len(batch.matched_jobs)

        to_apply = []
        catalog_entries = []
        for job in batch.matched_jobs:
            evaluated = self._planning.evaluate_job(
                job, self.profile, preferences=self.config.preferences
            )
            catalog_entries.append(self._catalog_entry(job))
            if not has_description(job):
                # can't judge fit yet; left unprocessed so the next run tries again
                continue
            if evaluated.decision is ApplicationDecision.APPLY:
                to_apply.append(evaluated)
            else:
                report.jobs_skipped_by_score += 1
                report.results.append(
                    self._deduplicator.mark_processed(
                        job,
                        ProcessingOutcome.SKIPPED,
                        detail=f"score {evaluated.evaluation.match_score:.0f}: "
                        + "; ".join(evaluated.reasons),
                    )
                )

        try:
            self.catalog.upsert(catalog_entries)
        except OSError as exc:
            logger.warning("Could not update the job catalog: {}", exc)
        to_apply.sort(key=lambda e: e.evaluation.match_score, reverse=True)
        selected = to_apply[: self.config.max_applications_per_run]
        report.jobs_deferred_by_cap = len(to_apply) - len(selected)
        if selected and (problems := sample_data_problems(self.profile)):
            logger.warning(
                "Not applying to {} job(s): the profile still has sample data. {}",
                len(selected),
                " ".join(problems),
            )
            report.jobs_deferred_by_cap += len(selected)
            selected = []

        for evaluated in selected:
            job = evaluated.job
            logger.bind(company=job.company).info(
                "Applying ({}) to '{}' at {} (score {:.0f}).",
                self.config.mode.value,
                job.title,
                job.company,
                evaluated.evaluation.match_score,
            )
            outcome = await self._dispatcher.dispatch(job, self.profile)
            detail = "; ".join(filter(None, [outcome.error_message, *outcome.reasons])) or None
            processed = self._deduplicator.mark_processed(
                job,
                outcome.outcome,
                submission_status=outcome.submission_status,
                detail=detail,
            )
            report.results.append(processed)
            if outcome.outcome is ProcessingOutcome.SUBMITTED:
                report.jobs_submitted += 1
            elif outcome.outcome is ProcessingOutcome.FAILED:
                report.jobs_failed += 1
            elif self.config.mode is RunMode.DRY_RUN:
                report.jobs_prepared += 1

    async def _scan(self) -> ScanBatch:
        """One monitor scan, with copies of the same job on several boards merged."""
        batch = await self._monitor.scan(self._monitoring_config, self.profile)
        unique = dedupe_across_boards(batch.matched_jobs)
        merged = len(batch.matched_jobs) - len(unique)
        if merged:
            logger.info("Merged {} cross-board duplicate listing(s).", merged)
        return batch.model_copy(
            update={"matched_jobs": unique, "jobs_duplicate": batch.jobs_duplicate + merged}
        )

    async def _scheduled_run(self) -> None:
        await self.run_once()


def _build_providers(config: AutopilotConfig) -> list[BaseJobProvider]:
    """Company boards first, then keyword searches; a bad entry is logged and skipped."""
    providers: list[BaseJobProvider] = []
    for board in config.companies:
        problem = board.setup_problem()
        if problem:
            logger.warning("Skipping company board {}: {}", board.locator, problem)
            continue
        try:
            provider_cls = get_provider_class(board.provider)
            kwargs: dict[str, Any] = {"company_name": board.company_name}
            if issubclass(provider_cls, ResilientJobProvider):
                kwargs["options"] = board.options
            providers.append(provider_cls(board.locator, **kwargs))
        except Exception as exc:
            logger.warning("Skipping company board {}: {}", board.locator, exc)
    for search in config.searches:
        try:
            provider_cls = get_provider_class(search.board)
            providers.append(
                provider_cls(  # type: ignore[call-arg]
                    f"search:{search.board.value}:{'|'.join(search.keywords)}",
                    keywords=search.keywords,
                    locations=search.locations,
                    limit=search.limit,
                    max_pages=search.max_pages,
                    page_delay_seconds=search.page_delay_seconds,
                    options=search.options,
                )
            )
        except Exception as exc:
            logger.warning("Skipping {} search: {}", search.board.value, exc)
    return providers
