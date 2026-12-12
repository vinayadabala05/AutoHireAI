"""Dashboard endpoints: jobs, applying, live activity, board connections and
pending questions. The web app in `web/` is their only intended client.

Everything goes through the one `AutopilotService` the API already holds, so
the dashboard, the CLI and scheduled runs share the same ledger, catalog,
sessions and answer memory.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.api.autopilot import get_service
from app.api.settings_api import _raw_config, _write_yaml, config_path
from app.autopilot.catalog import MissingDescriptionError
from app.autopilot.profile_check import ProfileNotReadyError
from app.autopilot.service import AutopilotService
from app.browser_automation.answers import normalise_question

router = APIRouter(prefix="/api/v1", tags=["dashboard"])

CONNECT_BOARDS = {
    "linkedin": "LinkedIn",
    "naukri": "Naukri",
    "indeed": "Indeed",
    "foundit": "Foundit",
    "glassdoor": "Glassdoor",
}


def _svc() -> AutopilotService:
    return get_service()


# --------------------------------------------------------------------------- jobs


class ApplyBody(BaseModel):
    job_ids: list[str] = Field(default_factory=list)
    force: bool = False


def _with_queue_state(service: AutopilotService, row: dict[str, Any]) -> dict[str, Any]:
    if row["id"] in service.queued_job_ids and row["status"] not in ("applying",):
        row["status"] = "queued"
    return row


@router.get("/jobs")
async def list_jobs() -> dict[str, Any]:
    service = _svc()
    return {"jobs": [_with_queue_state(service, r) for r in service.catalog.list()]}


@router.post("/jobs/refresh")
async def refresh_jobs() -> dict[str, int]:
    return await _svc().refresh_catalog()


@router.get("/jobs/{job_id}")
async def job_detail(job_id: str) -> dict[str, Any]:
    service = _svc()
    row = service.catalog.detail(job_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found in the catalog.")
    folder = service.config.applications_dir / row["folder"] if row.get("folder") else None
    row["resume_url"] = (
        f"/api/v1/jobs/{job_id}/resume.html"
        if folder and (folder / "resume.html").exists()
        else None
    )
    pdf = _resume_pdf(folder)
    row["resume_pdf_url"] = f"/api/v1/jobs/{job_id}/resume.pdf" if pdf else None
    return _with_queue_state(service, row)


def _job_folder(service: AutopilotService, job_id: str) -> Path:
    entry = service.catalog.get(job_id)
    folder = service.catalog.folder_for(entry) if entry else None
    if folder is None:
        raise HTTPException(status_code=404, detail="No documents for this job yet.")
    return folder


def _resume_pdf(folder: Path | None) -> Path | None:
    if folder is None or not folder.exists():
        return None
    pdfs = sorted(folder.glob("*_Resume.pdf")) or sorted(folder.glob("resume*.pdf"))
    return pdfs[0] if pdfs else None


@router.get("/jobs/{job_id}/resume.html")
async def resume_html(job_id: str) -> FileResponse:
    path = _job_folder(_svc(), job_id) / "resume.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="No resume for this job yet.")
    return FileResponse(path, media_type="text/html")


@router.get("/jobs/{job_id}/resume.pdf")
async def resume_pdf(job_id: str) -> FileResponse:
    pdf = _resume_pdf(_job_folder(_svc(), job_id))
    if pdf is None:
        raise HTTPException(status_code=404, detail="No PDF for this job yet.")
    return FileResponse(pdf, media_type="application/pdf", filename=pdf.name)


@router.post("/jobs/{job_id}/tailor")
async def tailor_job(job_id: str) -> dict[str, Any]:
    try:
        return await _svc().tailor_catalog_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found in the catalog.") from exc
    except (MissingDescriptionError, ProfileNotReadyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/jobs/apply")
async def apply_jobs(body: ApplyBody) -> dict[str, int]:
    if not body.job_ids:
        raise HTTPException(status_code=422, detail="Choose at least one job.")
    return {"queued": _svc().queue_applications(body.job_ids, force=body.force)}


@router.post("/jobs/apply-all")
async def apply_all() -> dict[str, int]:
    return {"queued": _svc().queue_top_matches()}


# --------------------------------------------------------------------------- activity


def _event_for_web(service: AutopilotService, event: Any) -> dict[str, Any]:
    data = event.model_dump(mode="json")
    extra = data.get("data") or {}
    title, company = extra.get("title"), extra.get("company")
    if (not title) and event.job_id:
        entry = service.catalog.get(event.job_id)
        if entry is not None:
            title, company = entry.title, entry.company
    shot = data.get("screenshot_path")
    return {
        **data,
        "job_title": title,
        "company": company,
        "screenshot_url": f"/api/v1/screenshots?path={shot}" if shot else None,
    }


@router.get("/activity")
async def activity(limit: int = 200) -> list[dict[str, Any]]:
    service = _svc()
    return [_event_for_web(service, e) for e in service.browser.recent_activity(limit)]


@router.get("/activity/stream")
async def activity_stream(request: Request) -> StreamingResponse:
    service = _svc()

    async def events() -> Any:
        subscription = service.browser.subscribe_activity()
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(subscription.get(), timeout=15)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(_event_for_web(service, event))}\n\n"
        finally:
            subscription.close()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/screenshots")
async def screenshot(path: str) -> FileResponse:
    root = _svc().config.data_dir.resolve()
    target = Path(path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(status_code=404, detail="Screenshot not found.")
    return FileResponse(target)


# --------------------------------------------------------------------------- questions


class AnswerItem(BaseModel):
    id: str
    answer: str


class AnswersBody(BaseModel):
    answers: list[AnswerItem]
    retry: bool = True


@router.get("/questions")
async def questions() -> list[dict[str, Any]]:
    """One row per distinct question; answering it clears it on every job."""
    rows: dict[str, dict[str, Any]] = {}
    for pending in _svc().browser.pending_questions():
        for q in pending.questions:
            key = normalise_question(q.label)
            row = rows.get(key)
            if row is None:
                rows[key] = {
                    "id": f"{pending.job_id}::{q.label}",
                    "question": q.label,
                    "options": q.options,
                    "input_type": q.input_type,
                    "job_title": pending.title,
                    "company": pending.company,
                    "job_ids": [pending.job_id],
                }
            else:
                row["job_ids"].append(pending.job_id)
                row["job_title"] = f"{len(row['job_ids'])} jobs ask this"
                row["company"] = ""
    return list(rows.values())


@router.post("/questions/answers")
async def answer_questions(body: AnswersBody) -> dict[str, int]:
    service = _svc()
    by_job: dict[str, dict[str, str]] = {}
    for item in body.answers:
        job_id, _, label = item.id.partition("::")
        if label and item.answer.strip():
            by_job.setdefault(job_id, {})[label] = item.answer.strip()
    for job_id, answers in by_job.items():
        service.browser.submit_answers(job_id, answers)
    retried = 0
    if body.retry:
        ready = [
            p.job_id for p in service.browser.pending_jobs() if service.dispatcher.pending_ready(p)
        ]
        if ready:
            service.spawn(service.retry_pending(ready))
            retried = len(ready)
    return {"saved": sum(len(a) for a in by_job.values()), "retried": retried}


# --------------------------------------------------------------------------- boards


class BoardUpdate(BaseModel):
    mode: str | None = None
    daily_cap: int | None = Field(default=None, ge=0, le=500)


def _check_board(board: str) -> str:
    if board not in CONNECT_BOARDS:
        raise HTTPException(status_code=404, detail=f"Unknown board '{board}'.")
    return board


@router.get("/boards")
async def boards() -> list[dict[str, Any]]:
    browser = _svc().browser
    sessions = {s.board: s for s in await browser.list_sessions()}
    usage = browser.board_usage()
    out = []
    for board, label in CONNECT_BOARDS.items():
        session = sessions.get(board)
        use = usage.get(board, {})
        status = browser.connect_status(board)
        out.append(
            {
                "board": board,
                "label": label,
                "connected": bool(session and session.connected),
                "valid": session.valid if session else None,
                "reason": session.reason if session else "",
                "connect_state": getattr(status.state, "value", str(status.state)),
                "connect_message": status.message,
                "mode": use.get("mode"),
                "daily_cap": use.get("daily_cap"),
                "used_today": use.get("used_today"),
                "blocked_until": use.get("blocked_until"),
            }
        )
    return out


@router.post("/boards/{board}/connect")
async def connect_board(board: str) -> dict[str, Any]:
    status = _svc().browser.start_connect(_check_board(board))
    return status.model_dump(mode="json")


@router.post("/boards/{board}/disconnect")
async def disconnect_board(board: str) -> dict[str, bool]:
    return {"disconnected": _svc().browser.disconnect_board(_check_board(board))}


@router.put("/boards/{board}")
async def update_board(board: str, body: BoardUpdate) -> dict[str, bool]:
    from app.api.autopilot import reload_service
    from app.autopilot.config import AutopilotConfig

    _check_board(board)
    if body.mode is not None and body.mode not in ("review", "submit"):
        raise HTTPException(status_code=422, detail="mode must be review or submit.")
    raw = _raw_config()
    boards_cfg = dict(raw.get("boards") or {})
    entry = dict(boards_cfg.get(board) or {})
    if body.mode is not None:
        entry["mode"] = body.mode
    if body.daily_cap is not None:
        entry["daily_cap"] = body.daily_cap
    boards_cfg[board] = entry
    raw["boards"] = boards_cfg
    AutopilotConfig.model_validate(raw)
    _write_yaml(config_path(), raw)
    await reload_service()
    return {"saved": True}


# --------------------------------------------------------------------------- sources


@router.post("/sources/check")
async def check_sources() -> list[dict[str, Any]]:
    """Run every configured board/company once (one page) and report the result."""
    from app.autopilot.source_check import check_sources as run_check

    return await run_check(_svc().config)
