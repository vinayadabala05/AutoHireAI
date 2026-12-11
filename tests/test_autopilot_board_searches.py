"""`AutopilotConfig.searches`, Workday/SmartRecruiters companies, provider
building, and cross-board de-duplication. No network: providers are built but
never fetched, or replaced by static in-memory providers."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.autopilot.config import AutopilotConfig, BoardSearch, CompanyBoard
from app.autopilot.crossboard import dedupe_across_boards, job_key
from app.autopilot.service import AutopilotService, _build_providers
from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.providers.base import BaseJobProvider
from app.job_discovery.providers.greenhouse import GreenhouseProvider
from app.job_discovery.providers.jsearch import JSearchProvider
from app.job_discovery.providers.linkedin import LinkedInProvider
from app.job_discovery.providers.smartrecruiters import SmartRecruitersProvider
from app.job_discovery.providers.workday import WorkdayProvider
from app.models.enums import JobSource
from tests.job_discovery_fixtures import sample_job
from tests.resume_fixtures import sample_career_profile
from tests.test_autopilot_service import _APPLY_EVERYTHING, _real_stack

EXAMPLE = Path("app/autopilot/examples/autohire.yaml")


def _job(board: str, url: str, apply_url: str, **overrides: object) -> DiscoveredJob:
    metadata = {"board": board, "apply_url": apply_url, "easy_apply": False}
    metadata.update(overrides.pop("metadata", {}))  # type: ignore[arg-type]
    values: dict[str, object] = {
        "title": "Senior Python Developer",
        "company": "Acme Technologies",
        "source_url": url,
        "metadata": metadata,
    }
    values.update(overrides)
    return sample_job(**values)


# -- config ------------------------------------------------------------------


def test_example_config_parses_with_searches() -> None:
    config = AutopilotConfig.model_validate(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")))
    boards = {s.board for s in config.searches}
    assert {JobProviderName.LINKEDIN, JobProviderName.NAUKRI, JobProviderName.JSEARCH} <= boards


def test_board_search_defaults_and_validation() -> None:
    search = BoardSearch(board="linkedin", keywords=["python"])  # type: ignore[arg-type]
    assert search.limit == 50 and search.max_pages == 3 and search.options == {}
    with pytest.raises(ValidationError, match="company board"):
        BoardSearch(board="greenhouse", keywords=["python"])  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        BoardSearch(board="indeed", keywords=["python"])  # type: ignore[arg-type]


def test_company_board_validation() -> None:
    workday = CompanyBoard(provider="workday", url="https://acme.wd5.myworkdayjobs.com/Acme")  # type: ignore[arg-type]
    assert workday.locator == "https://acme.wd5.myworkdayjobs.com/Acme"
    assert CompanyBoard(provider="smartrecruiters", board_token="Acme").locator == "Acme"  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="url"):
        CompanyBoard(provider="workday")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="board_token"):
        CompanyBoard(provider="greenhouse")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="searches"):
        CompanyBoard(provider="linkedin", board_token="x")  # type: ignore[arg-type]


def test_build_providers_from_companies_and_searches() -> None:
    config = AutopilotConfig(
        companies=[
            CompanyBoard(provider="greenhouse", board_token="stripe"),  # type: ignore[arg-type]
            CompanyBoard(  # type: ignore[arg-type]
                provider="workday",
                url="https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers",
                company_name="Acme",
                options={"fetch_details": False},
            ),
            CompanyBoard(provider="smartrecruiters", board_token="Visa"),  # type: ignore[arg-type]
        ],
        searches=[
            BoardSearch(  # type: ignore[arg-type]
                board="linkedin",
                keywords=["python developer"],
                locations=["Bengaluru"],
                limit=25,
                max_pages=2,
                page_delay_seconds=3,
                options={"f_TPR": "r604800"},
            ),
            BoardSearch(board="jsearch", keywords=["backend"], options={"country": "in"}),  # type: ignore[arg-type]
        ],
    )
    providers = _build_providers(config)
    greenhouse, workday, smart, linkedin, jsearch = providers
    assert isinstance(greenhouse, GreenhouseProvider)
    assert isinstance(workday, WorkdayProvider)
    assert workday.site.tenant == "acme" and workday.company_name == "Acme"
    assert workday.options == {"fetch_details": False}
    assert isinstance(smart, SmartRecruitersProvider) and smart.board_token == "Visa"
    assert isinstance(linkedin, LinkedInProvider)
    assert linkedin.keywords == ["python developer"]
    assert linkedin.locations == ["Bengaluru"]
    assert linkedin.limit == 25 and linkedin.max_pages == 2
    assert linkedin.page_delay_seconds == 3
    assert linkedin.options == {"f_TPR": "r604800"}
    assert isinstance(jsearch, JSearchProvider)


# -- cross-board dedupe -----------------------------------------------------


def test_job_key_normalizes_title_and_company_suffixes() -> None:
    a = _job(
        "linkedin",
        "https://linkedin.com/1",
        "https://linkedin.com/1",
        title="Senior Python Developer (Remote)",
        company="Acme Technologies Pvt. Ltd.",
    )
    b = _job(
        "naukri",
        "https://naukri.com/1",
        "https://naukri.com/1",
        title="senior python developer - remote",
        company="ACME Technologies",
    )
    assert job_key(a) == job_key(b)


def test_prefers_company_ats_then_direct_apply_then_easy_apply() -> None:
    linkedin = _job(
        "linkedin",
        "https://www.linkedin.com/jobs/view/1/",
        "https://www.linkedin.com/jobs/view/1/",
        metadata={"easy_apply": True},
    )
    naukri_direct = _job(
        "naukri",
        "https://www.naukri.com/job-1",
        "https://careers.acme.example/apply/1",
        company="Acme Technologies Pvt Ltd",
    )
    greenhouse = _job(
        "greenhouse",
        "https://boards.greenhouse.io/acme/jobs/1",
        "https://boards.greenhouse.io/acme/jobs/1",
    )
    other = sample_job(title="Data Engineer", source_url="https://x.example/2")

    unique = dedupe_across_boards([linkedin, naukri_direct, other, greenhouse])
    assert [j.metadata.get("board") for j in unique][0] == "greenhouse"
    assert len(unique) == 2
    kept = unique[0]
    assert {c["board"] for c in kept.metadata["also_on"]} == {"linkedin", "naukri"}

    unique = dedupe_across_boards([linkedin, naukri_direct])
    assert unique[0].metadata["board"] == "naukri"  # direct company apply_url wins

    jsearch_indeed = _job(
        "indeed", "https://in.indeed.com/viewjob?jk=1", "https://in.indeed.com/viewjob?jk=1"
    )
    assert dedupe_across_boards([jsearch_indeed, linkedin])[0].metadata["board"] == "linkedin"


def test_kept_job_borrows_a_richer_description() -> None:
    card = _job(
        "company_site",
        "https://careers.acme.example/1",
        "https://careers.acme.example/1",
        description="",
    )
    rich = _job(
        "naukri",
        "https://naukri.com/1",
        "https://naukri.com/1",
        description="Python " * 60,
        skills=["Python"],
    )
    [kept] = dedupe_across_boards([card, rich])
    assert kept.source_url == "https://careers.acme.example/1"
    assert kept.description.startswith("Python")
    assert kept.skills == ["Python"]


class _BoardProvider(BaseJobProvider):
    def __init__(self, name: JobProviderName, jobs: list[DiscoveredJob]) -> None:
        super().__init__(name.value)
        self._name = name
        self._jobs = jobs

    @property
    def provider_name(self) -> JobProviderName:
        return self._name

    @property
    def source(self) -> JobSource:
        return JobSource.OTHER

    async def fetch_jobs(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        return list(self._jobs)


async def test_service_merges_cross_board_duplicates(tmp_path: Path) -> None:
    config = AutopilotConfig(
        data_dir=tmp_path / "autopilot", thresholds=_APPLY_EVERYTHING, enhance_with_llm=False
    )
    planning, dispatcher = _real_stack(config)
    linkedin = _job(
        "linkedin", "https://www.linkedin.com/jobs/view/1/", "https://careers.acme.example/apply/1"
    )
    naukri = _job(
        "naukri",
        "https://www.naukri.com/job-1",
        "https://www.naukri.com/job-1",
        company="Acme Technologies Pvt Ltd",
    )
    service = AutopilotService(
        config,
        sample_career_profile(),
        providers=[
            _BoardProvider(JobProviderName.LINKEDIN, [linkedin]),
            _BoardProvider(JobProviderName.NAUKRI, [naukri]),
        ],
        planning_service=planning,
        dispatcher=dispatcher,
    )

    previews = await service.preview()
    assert len(previews) == 1
    assert previews[0].url == "https://www.linkedin.com/jobs/view/1/"

    report = await service.run_once()
    assert report.jobs_discovered == 2
    assert report.jobs_duplicate == 1
    assert report.jobs_matched == 1
