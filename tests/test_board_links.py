"""Pasted career-site links: platform links become tokens, wrong ones are explained."""

import httpx
import pytest

from app.autopilot.config import AutopilotConfig, CompanyBoard
from app.autopilot.source_check import _classify, check_sources
from app.job_discovery.board_links import normalise_token, platform_of, setup_problem
from app.job_discovery.models import JobProviderName as P


@pytest.mark.parametrize(
    ("provider", "link", "token"),
    [
        (P.GREENHOUSE, "https://boards.greenhouse.io/stripe", "stripe"),
        (P.GREENHOUSE, "https://job-boards.greenhouse.io/stripe/jobs/123?gh_src=x", "stripe"),
        (P.GREENHOUSE, "https://boards.greenhouse.io/embed/job_board?for=airbnb", "airbnb"),
        (P.GREENHOUSE, "https://boards-api.greenhouse.io/v1/boards/figma/jobs", "figma"),
        (P.LEVER, "jobs.lever.co/palantir", "palantir"),
        (P.ASHBY, "https://jobs.ashbyhq.com/ramp/abc", "ramp"),
        (P.WORKABLE, "https://apply.workable.com/huggingface/", "huggingface"),
        (P.SMARTRECRUITERS, "https://careers.smartrecruiters.com/Visa", "Visa"),
        (P.GREENHOUSE, "stripe", "stripe"),
    ],
)
def test_platform_links_become_tokens(provider: P, link: str, token: str) -> None:
    assert normalise_token(provider, link) == token
    assert CompanyBoard(provider=provider, board_token=link).board_token == token
    assert setup_problem(provider, token) is None


def test_company_own_website_is_explained() -> None:
    problem = setup_problem(P.SMARTRECRUITERS, "https://careers.tcs.com/")
    assert problem and "own careers website" in problem and "SmartRecruiters" in problem


def test_platform_homepage_is_explained() -> None:
    problem = setup_problem(P.GREENHOUSE, "https://job-boards.greenhouse.io/")
    assert problem and "homepage" in problem


def test_wrong_platform_is_explained() -> None:
    problem = setup_problem(P.LEVER, "https://boards.greenhouse.io/stripe")
    assert problem and "Choose Greenhouse" in problem
    assert platform_of("https://acme.wd5.myworkdayjobs.com/Careers")[0] is P.WORKDAY


def test_workday_links() -> None:
    assert setup_problem(P.WORKDAY, "", "https://acme.wd5.myworkdayjobs.com/en-US/Careers") is None
    assert "missing the career-site name" in (
        setup_problem(P.WORKDAY, "", "https://acme.wd5.myworkdayjobs.com/en-US") or ""
    )
    assert "own careers website" in (setup_problem(P.WORKDAY, "", "https://acme.com/jobs") or "")


async def test_source_check_reports_setup_problems_and_missing_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JSEARCH_API_KEY", "")
    config = AutopilotConfig.model_validate(
        {
            "target_roles": ["python developer"],
            "companies": [
                {"provider": "smartrecruiters", "board_token": "https://careers.tcs.com/"}
            ],
            "searches": [{"board": "jsearch", "keywords": ["python"]}],
        }
    )
    rows = await check_sources(config)
    kinds = {r["source"]: r["kind"] for r in rows}
    assert kinds == {"smartrecruiters": "wrong_setup", "jsearch": "missing_key"}
    assert all(r["seconds"] == 0.0 for r in rows)  # nothing was sent to any site


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com")
    return httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(code, request=request)
    )


def test_status_codes_get_plain_messages() -> None:
    assert _classify(_status_error(429))[0] == "rate_limited"
    assert _classify(_status_error(406))[0] == "blocked"
    assert _classify(_status_error(404))[0] == "not_found"
    assert _classify(RuntimeError("workday returned HTTP 429 for https://x"))[0] == "rate_limited"
    assert _classify(RuntimeError("naukri returned HTTP 406 for https://x"))[0] == "blocked"
