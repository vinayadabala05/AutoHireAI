"""Live activity log: structured step events for every auto-apply action.

Each event is appended to `data/autopilot/activity.jsonl` and published on
an in-process async bus, so the web API can stream progress (e.g. over SSE
or a WebSocket) while a run is going:

    log = get_activity_log(config.data_dir / "activity.jsonl")
    async with log.subscribe() as events:
        async for event in events:
            await websocket.send_json(event.model_dump(mode="json"))

`get_activity_log()` returns one shared instance per file path, so the
dispatcher that emits and the API route that subscribes see the same bus
without passing objects around.
"""

import asyncio
import contextlib
import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from loguru import logger
from pydantic import BaseModel, Field


class ActivityEvent(BaseModel):
    job_id: str | None
    step: str
    message: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    board: str | None = None
    status: str | None = None
    screenshot_path: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


ActivityCallback = Callable[[ActivityEvent], Awaitable[None] | None]


class ActivitySubscription:
    """Async iterator over new events; close it (or use `async with`) when done."""

    def __init__(self, log: "ActivityLog", maxsize: int) -> None:
        self._log = log
        self.queue: asyncio.Queue[ActivityEvent] = asyncio.Queue(maxsize=maxsize)

    def __aiter__(self) -> AsyncIterator[ActivityEvent]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[ActivityEvent]:
        while True:
            yield await self.queue.get()

    async def get(self) -> ActivityEvent:
        return await self.queue.get()

    def close(self) -> None:
        self._log._subscribers.discard(self)  # noqa: SLF001

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class ActivityLog:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._subscribers: set[ActivitySubscription] = set()
        self._callbacks: list[ActivityCallback] = []

    async def emit(
        self,
        job_id: str | None,
        step: str,
        message: str,
        *,
        board: str | None = None,
        status: str | None = None,
        screenshot_path: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> ActivityEvent:
        event = ActivityEvent(
            job_id=job_id,
            step=step,
            message=message,
            board=board,
            status=status,
            screenshot_path=screenshot_path,
            data=data or {},
        )
        await self.publish(event)
        return event

    async def publish(self, event: ActivityEvent) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(event.model_dump_json() + "\n")
        except OSError as exc:
            logger.warning("Could not write activity log: {}", exc)
        logger.bind(job_id=event.job_id, step=event.step).info("{}", event.message)
        for subscription in list(self._subscribers):
            # slow consumer: drop rather than stall the browser
            with contextlib.suppress(asyncio.QueueFull):
                subscription.queue.put_nowait(event)
        for callback in list(self._callbacks):
            try:
                result = callback(event)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.warning("Activity callback failed: {}", exc)

    def subscribe(self, maxsize: int = 1000) -> ActivitySubscription:
        subscription = ActivitySubscription(self, maxsize)
        self._subscribers.add(subscription)
        return subscription

    def add_callback(self, callback: ActivityCallback) -> Callable[[], None]:
        """Register `callback` for every event; returns a function that removes it."""
        self._callbacks.append(callback)
        return lambda: self._callbacks.remove(callback) if callback in self._callbacks else None

    def recent(self, limit: int = 100, job_id: str | None = None) -> list[ActivityEvent]:
        if not self.path.exists():
            return []
        events: list[ActivityEvent] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                event = ActivityEvent.model_validate(json.loads(line))
            except ValueError:
                continue
            if job_id is None or event.job_id == job_id:
                events.append(event)
        return events[-limit:]


_LOGS: dict[Path, ActivityLog] = {}


def get_activity_log(path: Path | str) -> ActivityLog:
    """The shared `ActivityLog` for `path` (one bus per file, per process)."""
    key = Path(path).resolve()
    if key not in _LOGS:
        _LOGS[key] = ActivityLog(path)
    return _LOGS[key]
