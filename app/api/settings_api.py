"""Dashboard endpoints for the profile file and the autopilot config file.

Both live as YAML on disk (`config/profile.yaml`, `config/autohire.yaml`).
Every write is validated against the real models before it touches the
file, and the previous version is kept as `<name>.bak`, so a bad edit from
the dashboard can never leave the autopilot unable to start.
"""

import contextlib
import os
import re
import shutil
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from app.api.autopilot import get_service, reload_service
from app.autopilot.config import DEFAULT_CONFIG_PATH, AutopilotConfig
from app.autopilot.profile_file import profile_from_dict

router = APIRouter(prefix="/api/v1", tags=["dashboard"])

_EDITABLE_SETTINGS = {
    "mode",
    "target_roles",
    "exclude_title_keywords",
    "searches",
    "companies",
    "max_applications_per_run",
    "polling_interval_minutes",
}
_MAX_RESUME_BYTES = 10 * 1024 * 1024
_WORK_TYPES = {"any", "remote", "hybrid", "onsite"}


def config_path() -> Path:
    return Path(os.environ.get("AUTOPILOT_CONFIG", str(DEFAULT_CONFIG_PATH)))


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise HTTPException(
            status_code=409,
            detail=f"'{path}' not found. Run `python -m app.autopilot init` first.",
        )
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    if path.exists():
        shutil.copyfile(path, path.with_suffix(path.suffix + ".bak"))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False),
        encoding="utf-8",
    )
    tmp.replace(path)


def _validation_detail(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(p) for p in err.get("loc", ()))
        parts.append(f"{loc}: {err.get('msg')}" if loc else str(err.get("msg")))
    return "; ".join(parts)


def _raw_config() -> dict[str, Any]:
    return _read_yaml(config_path())


def _profile_path() -> Path:
    raw = _raw_config()
    return Path(raw.get("profile_path") or AutopilotConfig().profile_path)


# --------------------------------------------------------------------------- profile


class ProfilePatch(BaseModel):
    personal_info: dict[str, Any] | None = None
    skills: list[str] | None = None


class ProfileYaml(BaseModel):
    yaml: str


def _save_profile(data: dict[str, Any]) -> None:
    if not isinstance(data.get("personal_info") or {}, dict):
        raise HTTPException(status_code=422, detail="personal_info must be a mapping.")
    try:
        profile_from_dict(data)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_validation_detail(exc)) from exc
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid profile: {exc}") from exc
    _write_yaml(_profile_path(), data)


@router.get("/profile")
async def get_profile() -> dict[str, Any]:
    path = _profile_path()
    data = _read_yaml(path)
    raw = _raw_config()
    from app.autopilot.profile_check import sample_data_problems

    try:
        problems = sample_data_problems(profile_from_dict(data))
    except Exception:  # an unfinished profile is shown, not rejected, here
        problems = []
    return {
        **data,
        "yaml": path.read_text(encoding="utf-8"),
        "resume_file": raw.get("resume_file"),
        "sample_problems": problems,
    }


@router.patch("/profile")
async def patch_profile(body: ProfilePatch) -> dict[str, bool]:
    data = _read_yaml(_profile_path())
    if body.personal_info is not None:
        personal = dict(data.get("personal_info") or {})
        for key, value in body.personal_info.items():
            value = (value or "").strip() if isinstance(value, str) else value
            if value:
                personal[key] = value
            else:
                personal.pop(key, None)
        data["personal_info"] = personal
    if body.skills is not None:
        existing = {
            str(s.get("name", "")).lower(): s
            for s in data.get("skills") or []
            if isinstance(s, dict)
        }
        skills = []
        for name in body.skills:
            name = name.strip()
            if name:
                skills.append(existing.get(name.lower(), {"name": name}))
        data["skills"] = skills
    _save_profile(data)
    await reload_service()
    return {"saved": True}


@router.put("/profile")
async def put_profile(body: ProfileYaml) -> dict[str, bool]:
    try:
        data = yaml.safe_load(body.yaml) or {}
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=422, detail=f"Not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="The profile must be a YAML mapping.")
    _save_profile(data)
    await reload_service()
    return {"saved": True}


@router.post("/profile/resume")
async def upload_resume(request: Request) -> dict[str, str]:
    """Raw-body upload (no multipart dependency): the file bytes are the body,
    the original name is in the `X-Filename` header."""
    name = request.headers.get("x-filename", "resume.pdf")
    suffix = Path(name).suffix.lower()
    if suffix not in {".pdf", ".doc", ".docx"}:
        raise HTTPException(status_code=422, detail="Upload a PDF, DOC or DOCX file.")
    body = await request.body()
    if not body:
        raise HTTPException(status_code=422, detail="The file is empty.")
    if len(body) > _MAX_RESUME_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 10 MB.")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem)[:60] or "resume"
    dest = config_path().parent / f"{safe}{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    raw = _raw_config()
    raw["resume_file"] = dest.as_posix()
    _write_yaml(config_path(), raw)
    await reload_service()
    return {"resume_file": dest.as_posix()}


@router.delete("/profile/resume")
async def clear_resume() -> dict[str, bool]:
    raw = _raw_config()
    raw.pop("resume_file", None)
    _write_yaml(config_path(), raw)
    await reload_service()
    return {"cleared": True}


# --------------------------------------------------------------------------- settings


@router.get("/settings")
async def get_settings() -> dict[str, Any]:
    raw = _raw_config()
    try:
        cfg = AutopilotConfig.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_validation_detail(exc)) from exc
    scheduled = False
    with contextlib.suppress(HTTPException):
        scheduled = get_service().is_running
    dumped = cfg.model_dump(mode="json")
    return {
        **{k: dumped.get(k) for k in _EDITABLE_SETTINGS},
        "ats": dumped.get("ats"),
        "work_type": (dumped.get("filters") or {}).get("base", {}).get("work_arrangement") or "any",
        "scheduled": scheduled,
    }


@router.put("/settings")
async def put_settings(body: dict[str, Any]) -> dict[str, bool]:
    raw = _raw_config()
    for key in _EDITABLE_SETTINGS:
        if key in body:
            raw[key] = body[key]
    if isinstance(body.get("ats"), dict):
        raw["ats"] = {**(raw.get("ats") or {}), **body["ats"]}
    if "work_type" in body:
        work_type = body["work_type"] or "any"
        if work_type not in _WORK_TYPES:
            raise HTTPException(status_code=422, detail=f"Unknown work type '{work_type}'.")
        filters = raw.setdefault("filters", {}) or {}
        raw["filters"] = filters
        base = filters.setdefault("base", {}) or {}
        filters["base"] = base
        base["work_arrangement"] = None if work_type == "any" else work_type
    try:
        config = AutopilotConfig.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_validation_detail(exc)) from exc
    problems = [
        f"{board.company_name or board.locator}: {problem}"
        for board in config.companies
        if (problem := board.setup_problem())
    ]
    if problems:
        raise HTTPException(status_code=422, detail=" | ".join(problems))
    # store pasted platform links as tokens (boards.greenhouse.io/stripe -> stripe)
    for entry, board in zip(raw.get("companies") or [], config.companies, strict=False):
        if isinstance(entry, dict) and entry.get("board_token"):
            entry["board_token"] = board.board_token
    _write_yaml(config_path(), raw)
    await reload_service()
    return {"saved": True}


@router.post("/profile/import")
async def import_profile(request: Request) -> dict[str, Any]:
    """Draft a profile from an uploaded resume (raw body, `X-Filename` header).

    Returns YAML for review; nothing is saved until you press Save.
    """
    from app.autopilot.resume_import import ResumeImportError, draft_profile

    name = request.headers.get("x-filename", "resume.pdf")
    body = await request.body()
    if not body:
        raise HTTPException(status_code=422, detail="The file is empty.")
    if len(body) > _MAX_RESUME_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 10 MB.")
    current: dict[str, Any] = {}
    with contextlib.suppress(HTTPException):
        current = _read_yaml(_profile_path())
    try:
        return await draft_profile(body, name, current)
    except ResumeImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
