"""Config, profile-file, blueprint, and portal-routing tests for the autopilot."""

from datetime import date
from pathlib import Path

import pytest

from app.autopilot.blueprint import BlueprintBuilder, to_career_context, to_job_posting
from app.autopilot.config import AutopilotConfig, RunMode
from app.autopilot.portals import (
    BOARD_TOKEN_KEY,
    PROVIDER_KEY,
    BoardStampingProvider,
    detect_portal,
    resolve_application_url,
)
from app.autopilot.profile_file import load_profile, profile_from_dict
from app.browser_automation.models import PortalType
from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import BaseJobProvider
from app.models.enums import JobSource
from tests.job_discovery_fixtures import sample_job
from tests.resume_fixtures import sample_career_profile

EXAMPLES = Path("app/autopilot/examples")


def test_example_config_loads_and_defaults_to_dry_run() -> None:
    config = AutopilotConfig.load(EXAMPLES / "autohire.yaml")
    assert config.mode is RunMode.DRY_RUN
    assert {c.provider for c in config.companies} == {
        JobProviderName.GREENHOUSE,
        JobProviderName.LEVER,
        JobProviderName.ASHBY,
    }
    assert config.form_answers.visa_sponsorship_required is False


def test_missing_config_points_to_init(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="init"):
        AutopilotConfig.load(tmp_path / "nope.yaml")


def test_dry_run_uses_a_separate_ledger() -> None:
    dry = AutopilotConfig(mode=RunMode.DRY_RUN)
    real = AutopilotConfig(mode=RunMode.SUBMIT)
    assert dry.history_path != real.history_path
    assert AutopilotConfig(mode=RunMode.REVIEW).history_path == real.history_path


def test_example_profile_loads_with_stable_user_id() -> None:
    first = load_profile(EXAMPLES / "profile.yaml")
    second = load_profile(EXAMPLES / "profile.yaml")
    assert first.personal_info.full_name == "Your Name"
    assert first.user_id == second.user_id
    assert first.skills and first.experience


def test_profile_from_dict_keeps_explicit_user_id() -> None:
    profile = profile_from_dict(
        {
            "user_id": "11111111-1111-1111-1111-111111111111",
            "personal_info": {"full_name": "A", "email": "a@example.com"},
        }
    )
    assert str(profile.user_id) == "11111111-1111-1111-1111-111111111111"


def test_career_context_conversion_maps_every_section() -> None:
    profile = sample_career_profile()
    context = to_career_context(profile, today=date(2026, 12, 1))
    assert context.full_name == profile.personal_info.full_name
    assert [s.name for s in context.skills] == [s.name for s in profile.skills]
    assert [p.name for p in context.projects] == [p.name for p in profile.projects]
    assert len(context.experiences) == len(profile.experience)
    for exp_input, exp in zip(context.experiences, profile.experience, strict=True):
        assert exp_input.is_current == exp.is_current
        if exp.is_current:
            assert exp_input.years_ago_ended == 0.0


def test_blueprint_builder_produces_a_tailored_blueprint() -> None:
    job = sample_job()
    assert to_job_posting(job).title == job.title
    blueprint = BlueprintBuilder().build(job, sample_career_profile())
    assert 0.0 <= blueprint.match_score <= 100.0
    assert blueprint.resume_sections


@pytest.mark.parametrize(
    ("url", "portal"),
    [
        ("https://boards.greenhouse.io/acme/jobs/1", PortalType.GREENHOUSE),
        ("https://jobs.lever.co/acme/abc", PortalType.LEVER),
        ("https://jobs.ashbyhq.com/acme/abc", PortalType.ASHBY),
        ("https://apply.workable.com/acme/j/ABC/", None),
        ("https://careers.acme.com/jobs/1", None),
    ],
)
def test_detect_portal_from_url(url: str, portal: PortalType | None) -> None:
    assert detect_portal(sample_job(source_url=url)) is portal


def test_greenhouse_custom_domain_is_routed_to_hosted_board() -> None:
    job = sample_job(
        source_url="https://stripe.com/jobs/listing/backend/123",
        metadata={PROVIDER_KEY: "greenhouse", BOARD_TOKEN_KEY: "stripe", "greenhouse_id": 123},
    )
    assert detect_portal(job) is PortalType.GREENHOUSE
    assert resolve_application_url(job) == (
        "https://job-boards.greenhouse.io/embed/job_app?for=stripe&token=123"
    )


def test_lever_and_ashby_go_straight_to_the_form() -> None:
    lever = sample_job(source_url="https://jobs.lever.co/acme/abc")
    ashby = sample_job(source_url="https://jobs.ashbyhq.com/acme/abc/")
    assert resolve_application_url(lever) == "https://jobs.lever.co/acme/abc/apply"
    assert resolve_application_url(ashby) == "https://jobs.ashbyhq.com/acme/abc/application"


class _StaticProvider(BaseJobProvider):
    def __init__(self, jobs: list[DiscoveredJob]) -> None:
        super().__init__("acme")
        self._jobs = jobs

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.LEVER

    @property
    def source(self) -> JobSource:
        return JobSource.COMPANY_SITE

    async def fetch_jobs(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        return list(self._jobs)


async def test_board_stamping_provider_records_origin() -> None:
    provider = BoardStampingProvider(_StaticProvider([sample_job(metadata={"lever_id": "x"})]))
    [job] = await provider.fetch_jobs(JobSearchQuery())
    assert job.metadata == {"lever_id": "x", PROVIDER_KEY: "lever", BOARD_TOKEN_KEY: "acme"}
    assert provider.provider_name is JobProviderName.LEVER


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Software Engineer, Backend, Growth", True),
        ("Backend Engineer (Payments)", True),
        ("Senior Python Developer", True),
        ("Corporate Accounting Analyst", False),
        ("Deal Pricing", False),
        ("Software Engineer Intern", False),
        ("Engineering Manager, Backend", False),
        ("Head of Platform Engineering", False),
    ],
)
def test_title_targeting(title: str, expected: bool) -> None:
    from app.autopilot.targeting import title_matches

    roles = ["software engineer", "backend engineer", "python developer"]
    excludes = ["intern", "manager", "head of"]
    assert title_matches(title, roles, excludes) is expected


def test_no_target_roles_means_any_title_except_excluded() -> None:
    from app.autopilot.targeting import title_matches

    assert title_matches("Deal Pricing", [], [])
    assert not title_matches("Sales Intern", [], ["intern"])
