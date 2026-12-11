"""ATS integration in the autopilot's DocumentRenderer: ats_report.json per job."""

import json
from pathlib import Path

from app.application_planning.package_builder import ApplicationPackageBuilder
from app.ats.models import AtsSettings
from app.autopilot.blueprint import BlueprintBuilder
from app.autopilot.config import AutopilotConfig
from app.autopilot.documents import (
    DocumentRenderer,
    rescore_application_folder,
    score_resume_for_job,
)
from app.cover_letter.service import CoverLetterGenerationService
from app.resume.service import ResumeGenerationService
from tests.ats_fixtures import fitting_job, stretch_job
from tests.resume_fixtures import make_llm_service, sample_career_profile


def _services() -> tuple[ResumeGenerationService, CoverLetterGenerationService]:
    return (
        ResumeGenerationService(make_llm_service([])),
        CoverLetterGenerationService(make_llm_service([])),
    )


async def _render(tmp_path: Path, job, **renderer_kwargs):  # type: ignore[no-untyped-def]
    resume_service, cover_service = _services()
    profile = sample_career_profile()
    builder = ApplicationPackageBuilder(resume_service, cover_service, enhance_with_llm=False)
    package = await builder.build(job, profile, BlueprintBuilder().build(job, profile), "job123")
    renderer = DocumentRenderer(
        resume_service, cover_service, tmp_path, render_pdf=False, **renderer_kwargs
    )
    return await renderer.render(renderer.polish(package), job)


async def test_render_writes_ats_report(tmp_path: Path) -> None:
    docs = await _render(tmp_path, fitting_job(), profile=sample_career_profile())
    assert docs.ats_report is not None and docs.ats_report.name == "ats_report.json"
    data = json.loads(docs.ats_report.read_text(encoding="utf-8"))
    assert data["target_met"] is True and data["score"] >= 90
    assert set(data["breakdown"]) >= {"hard_skills", "job_title", "parseability", "weights"}
    assert set(data["missing_keywords"]) >= {"on_profile_not_on_resume", "not_in_profile"}
    assert data["naturalness"]["score"] >= 0
    assert docs.ats == data
    assert docs.package is not None
    assert docs.resume_markdown.read_text(encoding="utf-8") == docs.package.resume_markdown
    assert "description" in json.loads((docs.folder / "job.json").read_text(encoding="utf-8"))


async def test_ats_can_be_disabled(tmp_path: Path) -> None:
    docs = await _render(tmp_path, fitting_job(), ats_settings=AtsSettings(enabled=False))
    assert docs.ats is None and not (docs.folder / "ats_report.json").exists()


async def test_rescore_folder_and_score_function(tmp_path: Path) -> None:
    docs = await _render(tmp_path, stretch_job(), profile=sample_career_profile())
    payload = rescore_application_folder(docs.folder, sample_career_profile())
    assert payload["rescored"] is True
    assert "Kubernetes" in payload["missing_keywords"]["not_in_profile"]
    assert json.loads((docs.folder / "ats_report.json").read_text(encoding="utf-8"))["rescored"]

    report = score_resume_for_job(docs.resume_markdown, stretch_job(), sample_career_profile())
    assert report.score == payload["score"]


def test_config_has_ats_defaults() -> None:
    config = AutopilotConfig()
    assert config.ats.target_score == 90 and config.ats.max_rounds == 3
    assert config.ats.humanize is True
    custom = AutopilotConfig.model_validate({"ats": {"target_score": 85, "max_rounds": 1}})
    assert custom.ats.target_score == 85 and custom.ats.max_rounds == 1
