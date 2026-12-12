"""Dashboard API: settings/profile files, job catalog, questions and boards.

Runs against a temporary config, profile and data dir; no network, no browser.
"""

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import app.api.autopilot as autopilot_api
from app.autopilot.catalog import JobCatalog, entry_from_job
from app.autopilot.config import AutopilotConfig
from app.browser_automation.answers import ScreeningQuestion
from app.browser_automation.service import BrowserAutomationService
from app.job_discovery.models import DiscoveredJob
from app.models.enums import JobSource

PROFILE = {
    "personal_info": {
        "full_name": "Asha Rao",
        "email": "asha@example.com",
        "phone": "+91 90000 00001",
        "location": "Bengaluru, India",
        "headline": "Backend Engineer",
        "summary": "Backend engineer building Python APIs.",
    },
    "experience": [
        {
            "title": "Software Engineer",
            "company_name": "Example Corp",
            "start_date": "2022-07-01",
            "is_current": True,
            "description": "Built the order backend.",
            "achievements": ["Moved 12 services to FastAPI"],
            "technologies": ["Python", "FastAPI", "PostgreSQL"],
        }
    ],
    "education": [
        {
            "institution": "Larkspur Institute of Technology",
            "degree": "B.Tech",
            "field_of_study": "Computer Science",
            "start_date": "2018-08-01",
            "end_date": "2022-05-31",
        }
    ],
    "skills": [{"name": "Python"}, {"name": "FastAPI"}, {"name": "PostgreSQL"}],
}


def _job(title: str, url: str, board: str) -> DiscoveredJob:
    return DiscoveredJob(
        title=title,
        company="Larkspur Health",
        location="Bengaluru, India",
        description="Python, FastAPI and PostgreSQL. 2+ years.",
        skills=["Python", "FastAPI", "PostgreSQL"],
        source=JobSource.COMPANY_SITE,
        source_url=url,
        metadata={"board": board, "apply_url": url, "easy_apply": board == "naukri"},
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(PROFILE), encoding="utf-8")
    cfg_path = tmp_path / "autohire.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "profile_path": str(profile_path),
                "mode": "dry_run",
                "data_dir": str(tmp_path / "data"),
                "enhance_with_llm": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AUTOPILOT_CONFIG", str(cfg_path))
    autopilot_api._service = None
    autopilot_api._stale = False

    cfg = AutopilotConfig.load(cfg_path)
    catalog = JobCatalog(cfg.data_dir, cfg.history_path, cfg.applications_dir)
    gh = _job("Backend Engineer", "https://boards.greenhouse.io/lark/jobs/1", "greenhouse")
    nk = _job("Data Engineer", "https://www.naukri.com/job-listings-2", "naukri")
    catalog.upsert(
        [
            entry_from_job(gh, score=88, decision="apply", reasons=["Skills match"]),
            entry_from_job(nk, score=70, decision="apply", reasons=["Partial"]),
        ]
    )
    from app.main import create_app

    with TestClient(create_app()) as client:
        yield client, cfg, cfg_path, profile_path, catalog, nk
    autopilot_api._service = None


def test_dashboard_is_served(env):
    client = env[0]
    assert client.get("/app/").status_code == 200
    assert client.get("/", follow_redirects=False).headers["location"] == "/app/"


def test_jobs_list_and_detail(env):
    client, *_ = env
    jobs = client.get("/api/v1/jobs").json()["jobs"]
    assert [j["title"] for j in jobs] == ["Backend Engineer", "Data Engineer"]
    assert jobs[0]["status"] == "new" and jobs[0]["board"] == "greenhouse"
    assert jobs[1]["easy_apply"] is True
    detail = client.get(f"/api/v1/jobs/{jobs[0]['id']}").json()
    assert detail["description"].startswith("Python")
    assert detail["resume_url"] is None and detail["ats"] is None
    assert client.get("/api/v1/jobs/nope").status_code == 404
    assert client.post("/api/v1/jobs/apply", json={"job_ids": []}).status_code == 422


def test_settings_roundtrip_and_validation(env):
    client, _, cfg_path, *_ = env
    body = {
        "mode": "review",
        "target_roles": ["backend engineer"],
        "searches": [{"board": "linkedin", "keywords": ["python"], "locations": ["Pune"]}],
        "companies": [{"provider": "greenhouse", "board_token": "stripe"}],
        "ats": {"target_score": 92},
    }
    assert client.put("/api/v1/settings", json=body).status_code == 200
    got = client.get("/api/v1/settings").json()
    assert got["mode"] == "review" and got["ats"]["target_score"] == 92
    assert got["searches"][0]["board"] == "linkedin"
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["data_dir"]  # untouched keys are kept
    assert cfg_path.with_suffix(".yaml.bak").exists()

    bad = client.put("/api/v1/settings", json={"searches": [{"board": "greenhouse"}]})
    assert bad.status_code == 422
    assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["mode"] == "review"


def test_profile_patch_put_and_upload(env):
    client, _, cfg_path, profile_path, *_ = env
    r = client.patch(
        "/api/v1/profile",
        json={"personal_info": {"full_name": "Asha R"}, "skills": ["Python", "Docker"]},
    )
    assert r.status_code == 200
    data = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    assert data["personal_info"]["full_name"] == "Asha R"
    assert [s["name"] for s in data["skills"]] == ["Python", "Docker"]

    assert client.put("/api/v1/profile", json={"yaml": "a: [broken"}).status_code == 422
    assert client.put("/api/v1/profile", json={"yaml": "personal_info: 5"}).status_code == 422

    up = client.post(
        "/api/v1/profile/resume",
        content=b"%PDF-1.4 x",
        headers={"X-Filename": "My Resume.pdf", "Content-Type": "application/octet-stream"},
    )
    assert up.status_code == 200
    stored = Path(up.json()["resume_file"])
    assert stored.parent == cfg_path.parent and stored.read_bytes() == b"%PDF-1.4 x"
    bad = client.post("/api/v1/profile/resume", content=b"x", headers={"X-Filename": "a.exe"})
    assert bad.status_code == 422


def test_questions_are_grouped_and_answers_remembered(env):
    client, cfg, _, _, catalog, nk = env
    browser = BrowserAutomationService.for_boards(cfg.boards, cfg.data_dir)
    entry = catalog.get(next(e for e in catalog.list() if e["board"] == "naukri")["id"])
    browser.engine.pending.put(
        entry.id,
        nk,
        "needs_answers",
        board="naukri",
        questions=[
            ScreeningQuestion(label="Notice period?", options=["15 days", "30d"], required=True),
            ScreeningQuestion(label="Current CTC", required=True),
        ],
    )
    qs = client.get("/api/v1/questions").json()
    assert {q["question"] for q in qs} == {"Notice period?", "Current CTC"}
    qid = next(q["id"] for q in qs if q["question"] == "Notice period?")
    r = client.post(
        "/api/v1/questions/answers",
        json={"answers": [{"id": qid, "answer": "30 days"}], "retry": False},
    )
    assert r.json() == {"saved": 1, "retried": 0}
    assert [q["question"] for q in client.get("/api/v1/questions").json()] == ["Current CTC"]
    assert "notice period" in " ".join(browser.remembered_answers()).lower()


def test_boards_list_and_update(env):
    client, _, cfg_path, *_ = env
    boards = client.get("/api/v1/boards").json()
    assert [b["board"] for b in boards] == ["linkedin", "naukri", "indeed", "foundit", "glassdoor"]
    assert all(b["connected"] is False for b in boards)
    assert boards[0]["mode"] == "review"
    r = client.put("/api/v1/boards/naukri", json={"mode": "submit", "daily_cap": 30})
    assert r.status_code == 200
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["boards"]["naukri"] == {"mode": "submit", "daily_cap": 30}
    assert client.put("/api/v1/boards/naukri", json={"mode": "yolo"}).status_code == 422
    assert client.post("/api/v1/boards/myspace/connect").status_code == 404


def test_catalog_status_from_ledger(tmp_path: Path):
    from datetime import UTC, datetime

    from app.browser_automation.models import SubmissionStatus
    from app.job_discovery.deduplication import content_hash
    from app.job_monitoring.history import MonitoringHistoryStore
    from app.job_monitoring.models import ProcessedJob, ProcessingOutcome

    history = tmp_path / "history.jsonl"
    catalog = JobCatalog(tmp_path, history, tmp_path / "applications")
    jobs = [_job(f"Role {i}", f"https://x.example/{i}", "greenhouse") for i in range(3)]
    catalog.upsert([entry_from_job(j, score=80, decision="apply", reasons=[]) for j in jobs])
    store = MonitoringHistoryStore(history)
    now = datetime.now(UTC)
    for job, outcome, sub, detail in [
        (jobs[0], ProcessingOutcome.SUBMITTED, SubmissionStatus.SUBMITTED, None),
        (jobs[1], ProcessingOutcome.SKIPPED, None, "Dry run: documents saved to x"),
        (jobs[2], ProcessingOutcome.SKIPPED, SubmissionStatus.NEEDS_ANSWERS, "2 questions"),
    ]:
        store.append(
            ProcessedJob(
                content_hash=content_hash(job),
                source_url=job.source_url,
                company=job.company,
                title=job.title,
                outcome=outcome,
                processed_at=now,
                submission_status=sub,
                detail=detail,
            )
        )
    status = {r["title"]: r["status"] for r in catalog.list()}
    assert status == {"Role 0": "submitted", "Role 1": "prepared", "Role 2": "needs_answers"}
