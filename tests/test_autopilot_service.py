"""End-to-end tests for `AutopilotService` and `AutopilotDispatcher`.

No network, LLM, or browser: job boards are a static in-memory provider,
the LLM is the scripted fake from the resume tests (and LLM enhancement is
off), PDFs are disabled, and the browser stage is either never reached
(dry run / unsupported portal) or replaced by a recording fake dispatcher.
"""

from pathlib import Path

from app.application_planning.decision import DecisionEngine, DecisionThresholds
from app.application_planning.package_builder import ApplicationPackageBuilder
from app.application_planning.planner import ApplicationPlanner
from app.application_planning.service import ApplicationPlanningService
from app.autopilot.config import AutopilotConfig, RunMode
from app.autopilot.dispatcher import AutopilotDispatcher
from app.autopilot.documents import DocumentRenderer
from app.autopilot.service import AutopilotService
from app.career_profile.models import CareerProfile
from app.cover_letter.service import CoverLetterGenerationService
from app.intelligence.models import ResumeBlueprint
from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import BaseJobProvider
from app.job_monitoring.models import DispatchOutcome, ProcessingOutcome
from app.models.enums import JobSource
from app.resume.service import ResumeGenerationService
from tests.job_discovery_fixtures import sample_job
from tests.resume_fixtures import make_llm_service, sample_career_profile

_APPLY_EVERYTHING = DecisionThresholds(apply_score_threshold=0.0, max_missing_required_skills=99)
_APPLY_NOTHING = DecisionThresholds(apply_score_threshold=100.0)


class _StaticProvider(BaseJobProvider):
    def __init__(self, jobs: list[DiscoveredJob]) -> None:
        super().__init__("acme")
        self.jobs = jobs

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.LEVER

    @property
    def source(self) -> JobSource:
        return JobSource.COMPANY_SITE

    async def fetch_jobs(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        return list(self.jobs)


class _RecordingDispatcher:
    def __init__(self) -> None:
        self.dispatched: list[str] = []
        self.closed = False

    async def dispatch(
        self, job: DiscoveredJob, profile: CareerProfile, blueprint: ResumeBlueprint | None = None
    ) -> DispatchOutcome:
        self.dispatched.append(job.title)
        return DispatchOutcome(outcome=ProcessingOutcome.SUBMITTED, reasons=["ok"])

    async def close(self) -> None:
        self.closed = True


def _jobs(n: int) -> list[DiscoveredJob]:
    return [
        sample_job(
            title=f"Backend Engineer {i}",
            source_url=f"https://jobs.lever.co/acme/job-{i}",
        )
        for i in range(n)
    ]


def _config(tmp_path: Path, **overrides: object) -> AutopilotConfig:
    values: dict[str, object] = {
        "data_dir": tmp_path / "autopilot",
        "thresholds": _APPLY_EVERYTHING,
        "enhance_with_llm": False,
    }
    values.update(overrides)
    return AutopilotConfig(**values)  # type: ignore[arg-type]


def _real_stack(config: AutopilotConfig) -> tuple[ApplicationPlanningService, AutopilotDispatcher]:
    resume_service = ResumeGenerationService(make_llm_service([]))
    cover_letter_service = CoverLetterGenerationService(make_llm_service([]))
    planning = ApplicationPlanningService(
        planner=ApplicationPlanner(decision_engine=DecisionEngine(config.thresholds)),
        package_builder=ApplicationPackageBuilder(
            resume_service, cover_letter_service, enhance_with_llm=False
        ),
    )
    renderer = DocumentRenderer(
        resume_service, cover_letter_service, config.applications_dir, render_pdf=False
    )
    return planning, AutopilotDispatcher(config, planning, renderer)


async def test_dry_run_generates_documents_and_records_once(tmp_path: Path) -> None:
    config = _config(tmp_path, mode=RunMode.DRY_RUN)
    planning, dispatcher = _real_stack(config)
    service = AutopilotService(
        config,
        sample_career_profile(),
        providers=[_StaticProvider(_jobs(2))],
        planning_service=planning,
        dispatcher=dispatcher,
    )

    report = await service.run_once()

    assert report.errors == []
    assert report.jobs_discovered == 2
    assert report.jobs_prepared == 2
    assert report.jobs_submitted == 0
    folders = sorted(config.applications_dir.iterdir())
    assert len(folders) == 2
    for folder in folders:
        assert (folder / "resume.md").read_text(encoding="utf-8").strip()
        assert (folder / "cover_letter.md").read_text(encoding="utf-8").strip()
        assert (folder / "resume.html").exists()
        assert "lever.co" in (folder / "job.json").read_text(encoding="utf-8")
    assert all("Dry run" in (r.detail or "") for r in report.results)

    again = await service.run_once()
    assert again.jobs_duplicate == 2
    assert again.jobs_matched == 0
    assert len(service.history()) == 2
    assert config.history_path.name == "dry_run_history.jsonl"


async def test_cap_applies_best_jobs_first_and_defers_the_rest(tmp_path: Path) -> None:
    config = _config(tmp_path, mode=RunMode.SUBMIT, max_applications_per_run=1)
    planning, _ = _real_stack(config)
    dispatcher = _RecordingDispatcher()
    service = AutopilotService(
        config,
        sample_career_profile(),
        providers=[_StaticProvider(_jobs(3))],
        planning_service=planning,
        dispatcher=dispatcher,  # type: ignore[arg-type]
    )

    first = await service.run_once()
    assert first.jobs_submitted == 1
    assert first.jobs_deferred_by_cap == 2
    assert len(service.history()) == 1  # deferred jobs are not recorded

    second = await service.run_once()
    assert second.jobs_duplicate == 1
    assert second.jobs_submitted == 1
    assert len(set(dispatcher.dispatched)) == 2

    await service.close()
    assert dispatcher.closed


async def test_low_scores_are_skipped_without_dispatch(tmp_path: Path) -> None:
    config = _config(tmp_path, mode=RunMode.SUBMIT, thresholds=_APPLY_NOTHING)
    planning, _ = _real_stack(config)
    dispatcher = _RecordingDispatcher()
    service = AutopilotService(
        config,
        sample_career_profile(),
        providers=[_StaticProvider(_jobs(2))],
        planning_service=planning,
        dispatcher=dispatcher,  # type: ignore[arg-type]
    )

    report = await service.run_once()

    assert dispatcher.dispatched == []
    assert report.jobs_skipped_by_score == 2
    assert all(r.outcome is ProcessingOutcome.SKIPPED for r in service.history())


async def test_preview_scores_without_recording(tmp_path: Path) -> None:
    config = _config(tmp_path)
    planning, dispatcher = _real_stack(config)
    service = AutopilotService(
        config,
        sample_career_profile(),
        providers=[_StaticProvider(_jobs(2))],
        planning_service=planning,
        dispatcher=dispatcher,
    )

    previews = await service.preview()

    assert len(previews) == 2
    assert previews[0].score >= previews[1].score
    assert service.history() == []


async def test_unsupported_portal_is_left_for_manual_apply(tmp_path: Path) -> None:
    config = _config(tmp_path, mode=RunMode.SUBMIT)
    planning, dispatcher = _real_stack(config)
    job = sample_job(source_url="https://apply.workable.com/acme/j/ABC/")

    outcome = await dispatcher.dispatch(job, sample_career_profile())

    assert outcome.outcome is ProcessingOutcome.SKIPPED
    assert "manually" in outcome.reasons[0]
    assert not config.applications_dir.exists()  # nothing generated, no browser opened


async def test_provider_failure_does_not_abort_the_run(tmp_path: Path) -> None:
    class _Broken(_StaticProvider):
        async def fetch_jobs(self, query: JobSearchQuery) -> list[DiscoveredJob]:
            raise RuntimeError("board down")

    config = _config(tmp_path, mode=RunMode.SUBMIT)
    planning, _ = _real_stack(config)
    service = AutopilotService(
        config,
        sample_career_profile(),
        providers=[_Broken([]), _StaticProvider(_jobs(1))],
        planning_service=planning,
        dispatcher=_RecordingDispatcher(),  # type: ignore[arg-type]
    )

    report = await service.run_once()

    assert report.errors == []
    assert report.jobs_submitted == 1


async def test_title_targeting_filters_unrelated_roles(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        mode=RunMode.SUBMIT,
        target_roles=["backend engineer"],
        exclude_title_keywords=["intern"],
    )
    planning, _ = _real_stack(config)
    jobs = [
        sample_job(title="Backend Engineer", source_url="https://jobs.lever.co/acme/1"),
        sample_job(title="Backend Engineer Intern", source_url="https://jobs.lever.co/acme/2"),
        sample_job(title="Corporate Accounting Analyst", source_url="https://jobs.lever.co/acme/3"),
    ]
    dispatcher = _RecordingDispatcher()
    service = AutopilotService(
        config,
        sample_career_profile(),
        providers=[_StaticProvider(jobs)],
        planning_service=planning,
        dispatcher=dispatcher,  # type: ignore[arg-type]
    )

    report = await service.run_once()

    assert dispatcher.dispatched == ["Backend Engineer"]
    assert report.jobs_filtered_out == 2


async def test_documents_never_contain_placeholders_or_markdown_in_letter(tmp_path: Path) -> None:
    config = _config(tmp_path, mode=RunMode.DRY_RUN)
    planning, dispatcher = _real_stack(config)
    profile = sample_career_profile().model_copy(update={"certificates": []})

    await dispatcher.dispatch(sample_job(source_url="https://jobs.lever.co/acme/9"), profile)

    [folder] = list(config.applications_dir.iterdir())
    resume = (folder / "resume.md").read_text(encoding="utf-8")
    letter = (folder / "cover_letter.md").read_text(encoding="utf-8")
    assert "on file._" not in resume
    assert "Backend Engineer" in letter and "Acme Corp" in letter
    body = letter.split("Dear Hiring Manager,", 1)[1]
    assert "###" not in body and "**" not in body
