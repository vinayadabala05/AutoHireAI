"""ResumeTailor: deterministic tailoring, LLM rounds with a fake LLM, and the
hard rule that nothing absent from the profile is ever added."""

from app.ats.facts import ProfileFacts
from app.ats.keywords import find_keywords
from app.ats.models import AtsSettings
from app.ats.tailor import ResumeTailor
from app.resume.models import ResumeSectionType
from app.resume.service import ResumeGenerationService
from tests.ats_fixtures import fitting_job, generated_resume, stretch_job
from tests.resume_fixtures import make_llm_service, sample_career_profile

FABRICATED = "Built Kubernetes clusters in Go at Google, saving 75% on cloud spend."


async def test_fitting_job_reaches_target_without_llm() -> None:
    job = fitting_job()
    result = await ResumeTailor().tailor(
        job, sample_career_profile(), document=await generated_resume(job)
    )
    assert result.used_llm is False
    assert result.ats.score >= 90
    assert result.target_met is True and result.reason == ""
    skills = result.document.section(ResumeSectionType.SKILLS)
    assert skills is not None and skills.content.startswith("- **Languages:** Python")


async def test_stretch_job_keeps_best_and_explains_missing_skills() -> None:
    job = stretch_job()
    profile = sample_career_profile()
    start = await generated_resume(job)
    result = await ResumeTailor().tailor(job, profile, document=start)

    assert result.target_met is False
    for skill in ("Kubernetes", "Redis", "Kafka", "Terraform"):
        assert skill in result.reason
        assert skill not in result.markdown
    assert "no LLM" in result.reason
    assert result.score_history[-1] >= result.score_history[0]
    summary = result.document.section(ResumeSectionType.SUMMARY)
    assert summary is not None and "Hands-on experience with" in summary.content


async def test_tailor_never_introduces_a_skill_absent_from_profile() -> None:
    job = stretch_job()
    profile = sample_career_profile()
    llm = make_llm_service([FABRICATED] * 100)
    tailor = ResumeTailor(llm_service=llm, settings=AtsSettings(max_rounds=3))

    result = await tailor.tailor(job, profile, document=await generated_resume(job), use_llm=True)

    assert result.used_llm is True
    assert llm.provider.calls > 0  # type: ignore[attr-defined]
    assert result.rejected_rewrites, "fabricated rewrites must be rejected"
    for claim in ("Kubernetes", "Google", "75%", " Go "):
        assert claim not in result.markdown
    allowed = ProfileFacts.from_profile(profile).keywords
    assert set(find_keywords(result.markdown)) <= allowed
    assert result.target_met is False
    assert "Kubernetes" in result.ats.missing_from_profile


async def test_honest_llm_rewrite_is_accepted() -> None:
    job = stretch_job()
    honest = (
        "Backend engineer with 5 years building Python web services on FastAPI, "
        "PostgreSQL, Docker and AWS."
    )
    llm = make_llm_service([honest])  # later calls echo the prompt and are discarded
    tailor = ResumeTailor(llm_service=llm, settings=AtsSettings(max_rounds=1))

    result = await tailor.tailor(
        job, sample_career_profile(), document=await generated_resume(job), use_llm=True
    )

    summary = result.document.section(ResumeSectionType.SUMMARY)
    assert summary is not None and summary.content.startswith(honest)
    assert result.rounds == 1


async def test_llm_not_used_when_no_key_configured() -> None:
    llm = make_llm_service([FABRICATED])  # test provider has no API key
    job = fitting_job()
    result = await ResumeTailor(llm_service=llm).tailor(
        job, sample_career_profile(), document=await generated_resume(job)
    )
    assert result.used_llm is False
    assert llm.provider.calls == 0  # type: ignore[attr-defined]


async def test_generates_resume_when_no_document_given() -> None:
    llm = make_llm_service([])
    tailor = ResumeTailor(ResumeGenerationService(llm), llm)
    result = await tailor.tailor(fitting_job(), sample_career_profile())
    assert result.markdown.startswith("# Jordan Smith")
    assert result.ats.score >= 90


async def test_document_only_mode_uses_resume_as_fact_base() -> None:
    job = stretch_job()
    llm = make_llm_service([FABRICATED] * 50)
    tailor = ResumeTailor(llm_service=llm)
    result = await tailor.tailor(job, document=await generated_resume(job), use_llm=True)
    assert "Kubernetes" not in result.markdown and "Google" not in result.markdown
    summary = result.summary()
    assert summary["target_met"] is False
    assert set(summary) >= {"score", "breakdown", "missing_keywords", "naturalness", "reason"}
