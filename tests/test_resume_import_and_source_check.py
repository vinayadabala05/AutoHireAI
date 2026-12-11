"""Resume import (rules and LLM paths) and the per-source check. No network."""

import io
import json
import zipfile
from types import SimpleNamespace

import pytest
import yaml

from app.autopilot.config import AutopilotConfig
from app.autopilot.resume_import import ResumeImportError, draft_profile, extract_text
from app.autopilot.source_check import check_sources
from app.job_discovery.models import DiscoveredJob, JobProviderName, JobSearchQuery
from app.job_discovery.providers.search_base import BlockedError, ResilientJobProvider
from app.models.enums import JobSource

RESUME = """ASHA RAO
Bengaluru, India | asha.rao@example.com | +91 98765 43210
linkedin.com/in/asha-rao | https://github.com/asharao

Summary
Backend engineer with 3 years building Python services.

Experience
Software Engineer, Example Corp (Jul 2022 - Present)
- Moved 12 services from Flask to FastAPI
- Cut p95 latency from 900ms to 180ms with Redis caching

Skills
Python, FastAPI, PostgreSQL, Redis, Docker, AWS

Education
B.Tech Computer Science, Example University, 2018 - 2022
"""


class FakeLLM:
    def __init__(self, reply: dict) -> None:
        self.provider = SimpleNamespace(config=SimpleNamespace(is_configured=True))
        self._reply = reply
        self.prompts: list[str] = []

    async def generate(self, request):
        self.prompts.append(request.prompt)
        return SimpleNamespace(content="Here you go:\n" + json.dumps(self._reply))


class NoLLM:
    provider = SimpleNamespace(config=SimpleNamespace(is_configured=False))


def _docx(text: str) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    paras = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in text.splitlines())
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body>{paras}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def test_extract_text_txt_and_docx():
    assert "FastAPI" in extract_text(RESUME.encode(), "cv.txt")
    assert "Example Corp" in extract_text(_docx(RESUME), "cv.docx")
    with pytest.raises(ResumeImportError):
        extract_text(b"hi", "cv.txt")
    with pytest.raises(ResumeImportError):
        extract_text(RESUME.encode(), "cv.exe")


async def test_rule_based_draft_keeps_current_profile():
    current = {"personal_info": {"full_name": "Old", "headline": "Engineer"}, "projects": [1]}
    out = await draft_profile(RESUME.encode(), "cv.txt", current, llm=NoLLM())
    assert out["used_llm"] is False
    data = yaml.safe_load(out["yaml"])
    pi = data["personal_info"]
    assert pi["full_name"] == "Asha Rao"
    assert pi["email"] == "asha.rao@example.com"
    assert pi["phone"].endswith("43210")
    assert pi["linkedin_url"] == "https://linkedin.com/in/asha-rao"
    assert pi["portfolio_url"] == "https://github.com/asharao"
    assert pi["headline"] == "Engineer"  # kept from the current profile
    assert data["projects"] == [1]
    names = {s["name"] for s in data["skills"]}
    assert {"Python", "FastAPI", "PostgreSQL", "Redis", "Docker", "AWS"} <= names
    assert "Resume text" in out["yaml"] and out["warnings"]


async def test_llm_draft_drops_skills_not_in_resume():
    reply = {
        "personal_info": {"full_name": "Asha Rao", "email": "asha.rao@example.com"},
        "experience": [
            {
                "title": "Software Engineer",
                "company_name": "Example Corp",
                "start_date": "2022-07-01",
                "is_current": True,
                "achievements": ["Moved 12 services from Flask to FastAPI"],
                "technologies": ["Python", "FastAPI"],
            }
        ],
        "education": [
            {
                "institution": "Example University",
                "degree": "B.Tech",
                "field_of_study": "Computer Science",
                "start_date": "2018-08-01",
                "end_date": "2022-05-31",
            }
        ],
        "skills": [{"name": "Python"}, {"name": "Kubernetes"}, {"name": "Redis"}],
    }
    llm = FakeLLM(reply)
    out = await draft_profile(RESUME.encode(), "cv.txt", {}, llm=llm)
    assert out["used_llm"] is True
    data = yaml.safe_load(out["yaml"])
    assert [s["name"] for s in data["skills"]] == ["Python", "Redis"]
    assert any("Kubernetes" in w for w in out["warnings"])
    assert data["experience"][0]["company_name"] == "Example Corp"
    assert "Example Corp" in llm.prompts[0]


async def test_llm_failure_falls_back_to_rules():
    llm = FakeLLM({"personal_info": "not a mapping"})
    out = await draft_profile(RESUME.encode(), "cv.txt", {}, llm=llm)
    assert out["used_llm"] is False
    assert yaml.safe_load(out["yaml"])["personal_info"]["email"] == "asha.rao@example.com"


# --------------------------------------------------------------------------- sources


class _Fake(ResilientJobProvider):
    board_name = "linkedin"

    def __init__(self, behaviour: str, **kw) -> None:
        super().__init__(keywords=["python"], locations=["Pune"], **kw)
        self.behaviour = behaviour

    @property
    def provider_name(self) -> JobProviderName:
        return JobProviderName.LINKEDIN

    @property
    def source(self) -> JobSource:
        return JobSource.LINKEDIN if hasattr(JobSource, "LINKEDIN") else JobSource.OTHER

    async def _fetch(self, query: JobSearchQuery) -> list[DiscoveredJob]:
        assert self.max_pages == 1
        if self.behaviour == "blocked":
            raise BlockedError("captcha page")
        if self.behaviour == "nokey":
            raise RuntimeError("JSEARCH_API_KEY is not configured")
        if self.behaviour == "empty":
            return []
        return [
            DiscoveredJob(
                title="Python Developer",
                company="Acme",
                source=JobSource.OTHER,
                source_url="https://example.com/1",
                description="x" * 300,
            )
        ]


async def test_check_sources_reports_each_outcome():
    providers = [_Fake(b) for b in ("ok", "empty", "blocked", "nokey")]
    rows = await check_sources(AutopilotConfig(), providers=providers)
    kinds = [r["kind"] for r in rows]
    assert kinds == ["ok", "empty", "blocked", "missing_key"]
    assert rows[0]["jobs"] == 1 and rows[0]["sample"][0]["has_description"] is True
    assert rows[0]["label"] == "linkedin: python (Pune)"
    assert rows[2]["ok"] is False and "captcha" in rows[2]["message"]


async def test_check_sources_with_nothing_configured():
    assert await check_sources(AutopilotConfig(), providers=[]) == []
