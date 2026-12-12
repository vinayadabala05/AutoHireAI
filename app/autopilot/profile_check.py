"""Stop resumes from going out with the sample profile's made-up history.

`app/autopilot/examples/profile.yaml` ships with placeholder entries
("Software Engineer at Example Corp", "B.Tech, Example University"). A
profile that still contains any of them would put a fake employer or degree
on every resume and form, so tailoring and applying refuse until they are
replaced with your own.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.career_profile.models import CareerProfile

EXAMPLE_PROFILE = Path(__file__).parent / "examples" / "profile.yaml"


class ProfileNotReadyError(ValueError):
    """The profile still contains sample data."""


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split()).lower()


@lru_cache(maxsize=1)
def _sample() -> dict[str, Any]:
    try:
        return yaml.safe_load(EXAMPLE_PROFILE.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def sample_data_problems(profile: CareerProfile) -> list[str]:
    """Plain-language list of sample entries still in the profile."""
    sample = _sample()
    problems: list[str] = []
    info = profile.personal_info
    if _norm(info.full_name) == _norm((sample.get("personal_info") or {}).get("full_name")):
        problems.append("Your name is still the sample 'Your Name'.")
    if _norm(info.email) == _norm((sample.get("personal_info") or {}).get("email")):
        problems.append(f"Your email is still the sample address ({info.email}).")
    for label, url in (
        ("LinkedIn link", getattr(info, "linkedin_url", None)),
        ("portfolio link", getattr(info, "portfolio_url", None)),
        ("GitHub link", getattr(info, "github_url", None)),
    ):
        if url and "your-handle" in str(url):
            problems.append(f"Your {label} is still the sample ({url}).")

    sample_jobs = {
        (_norm(e.get("company_name")), _norm(e.get("description")))
        for e in sample.get("experience") or []
    }
    for exp in profile.experience:
        if (_norm(exp.company_name), _norm(exp.description)) in sample_jobs:
            problems.append(
                f"Experience '{exp.title} at {exp.company_name}' is the sample entry, "
                "not your real job."
            )
    sample_projects = {
        (_norm(p.get("name")), _norm(p.get("description"))) for p in sample.get("projects") or []
    }
    for project in profile.projects:
        if (_norm(project.name), _norm(project.description)) in sample_projects:
            problems.append(f"Project '{project.name}' is the sample entry.")
    sample_schools = {
        (_norm(e.get("institution")), _norm(e.get("degree")), _norm(e.get("field_of_study")))
        for e in sample.get("education") or []
    }
    for edu in profile.education:
        key = (_norm(edu.institution), _norm(edu.degree), _norm(edu.field_of_study))
        if key in sample_schools:
            problems.append(
                f"Education '{edu.degree}, {edu.institution}' is the sample entry, "
                "not your real degree."
            )
    return problems


def require_real_profile(profile: CareerProfile) -> None:
    problems = sample_data_problems(profile)
    if problems:
        raise ProfileNotReadyError(
            "Your profile still has sample data, so resumes would show a fake employer or "
            "degree. Open Profile, press 'Import from my resume' (or edit the YAML), and "
            "replace: " + " ".join(problems)
        )
