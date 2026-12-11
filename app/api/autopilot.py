"""HTTP control for the job-search autopilot.

The service is built lazily from `AUTOPILOT_CONFIG` (default
`config/autohire.yaml`) on first use, so the API still starts, and
`/health` still works, before the autopilot is configured.
"""

import asyncio
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from app.autopilot.config import DEFAULT_CONFIG_PATH
from app.autopilot.service import AutopilotService, JobPreview, RunReport
from app.job_monitoring.models import ProcessedJob

router = APIRouter(prefix="/api/v1/autopilot", tags=["autopilot"])

_service: AutopilotService | None = None
_stale = False


def _idle(service: AutopilotService) -> bool:
    return not service.is_busy and not service.queued_job_ids


async def reload_service() -> None:
    """Pick up edited config/profile files: now if idle, otherwise once the
    current run and queued applications finish (never cancels them)."""
    global _stale, _service
    if _service is None:
        return
    if _idle(_service):
        was_running = _service.is_running
        await shutdown_service()
        if was_running:
            await get_service().start()
    else:
        _stale = True


def get_service() -> AutopilotService:
    global _service, _stale
    restart_schedule = False
    if _service is not None and _stale and _idle(_service):
        _stale = False
        old, _service = _service, None
        restart_schedule = old.is_running
        _keep(asyncio.create_task(old.close()))
    if _service is None:
        path = Path(os.environ.get("AUTOPILOT_CONFIG", str(DEFAULT_CONFIG_PATH)))
        try:
            _service = AutopilotService.from_config_file(path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # bad YAML / invalid profile: say so instead of a 500
            raise HTTPException(
                status_code=409, detail=f"Could not load the autopilot config or profile: {exc}"
            ) from exc
        if restart_schedule:
            _keep(asyncio.create_task(_service.start()))
    return _service


_tasks: set[asyncio.Task[Any]] = set()


def _keep(task: asyncio.Task[Any]) -> None:
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def shutdown_service() -> None:
    global _service
    if _service is not None:
        await _service.close()
        _service = None


@router.get("/status")
async def status() -> dict[str, Any]:
    service = get_service()
    return {
        "mode": service.config.mode.value,
        "companies": [c.model_dump(mode="json") for c in service.config.companies],
        "scheduled": service.is_running,
        "busy": service.is_busy,
        "polling_interval_minutes": service.config.polling_interval_minutes,
        "last_report": service.last_report,
    }


@router.get("/preview", response_model=list[JobPreview])
async def preview() -> list[JobPreview]:
    return await get_service().preview()


@router.post("/run", response_model=RunReport)
async def run_once() -> RunReport:
    service = get_service()
    if service.is_busy:
        raise HTTPException(status_code=409, detail="A run is already in progress.")
    return await service.run_once()


@router.post("/start")
async def start() -> dict[str, bool]:
    service = get_service()
    if not service.is_running:
        await service.start()
    return {"scheduled": True}


@router.post("/stop")
async def stop() -> dict[str, bool]:
    service = get_service()
    await service.stop()
    return {"scheduled": False}


@router.get("/history", response_model=list[ProcessedJob])
async def history(limit: int = 50) -> list[ProcessedJob]:
    return get_service().history(limit)
