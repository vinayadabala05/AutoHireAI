"""Jobs waiting on you: `data/autopilot/pending.json`.

A job lands here instead of being lost when auto-apply had to stop:

- `needs_answers`   - required questions had no trustworthy answer. The
                      questions are saved; answer them (CLI `answer`, or
                      `BrowserAutomationService.submit_answers()` from the web
                      API) and they go into answer memory for every later form.
- `needs_reconnect` - the board session was missing or expired.
- `blocked`         - the board showed a captcha / rate-limit page.
- `deferred`        - the board's daily cap was reached.

Each entry keeps the full job, so `retry` can re-run it without waiting for
it to be discovered again. `ready()` says whether its blocker is cleared.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from app.browser_automation.answers import ScreeningQuestion, normalise_question
from app.job_discovery.models import DiscoveredJob

RETRYABLE_STATUSES = frozenset({"needs_answers", "needs_reconnect", "blocked", "deferred"})


class PendingJob(BaseModel):
    job_id: str
    status: str
    reason: str = ""
    board: str | None = None
    url: str = ""
    title: str = ""
    company: str = ""
    job: DiscoveredJob
    questions: list[ScreeningQuestion] = Field(default_factory=list)
    """Still-unanswered required questions (only for `needs_answers`)."""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    attempts: int = 1


class PendingStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def all(self) -> list[PendingJob]:
        return list(self._load().values())

    def get(self, job_id: str) -> PendingJob | None:
        return self._load().get(job_id)

    def put(
        self,
        job_id: str,
        job: DiscoveredJob,
        status: str,
        *,
        reason: str = "",
        board: str | None = None,
        url: str = "",
        questions: list[ScreeningQuestion] | None = None,
    ) -> PendingJob:
        entries = self._load()
        previous = entries.get(job_id)
        entry = PendingJob(
            job_id=job_id,
            status=status,
            reason=reason,
            board=board,
            url=url or job.source_url,
            title=job.title,
            company=job.company,
            job=job,
            questions=_dedupe(questions or []),
            created_at=previous.created_at if previous else datetime.now(UTC),
            attempts=(previous.attempts + 1) if previous else 1,
        )
        entries[job_id] = entry
        self._save(entries)
        return entry

    def remove(self, job_id: str) -> bool:
        entries = self._load()
        removed = entries.pop(job_id, None) is not None
        if removed:
            self._save(entries)
        return removed

    def with_questions(self) -> list[PendingJob]:
        return [e for e in self.all() if e.status == "needs_answers" and e.questions]

    def resolve_questions(self, job_id: str, answered_keys: set[str]) -> PendingJob | None:
        """Drop answered questions from an entry; returns the updated entry."""
        entries = self._load()
        entry = entries.get(job_id)
        if entry is None:
            return None
        entry.questions = [q for q in entry.questions if q.key not in answered_keys]
        entry.updated_at = datetime.now(UTC)
        self._save(entries)
        return entry

    def resolve_question_everywhere(self, question: str) -> None:
        key = normalise_question(question)
        entries = self._load()
        for entry in entries.values():
            entry.questions = [q for q in entry.questions if q.key != key]
        self._save(entries)

    def _load(self) -> dict[str, PendingJob]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            return {}
        return {k: PendingJob.model_validate(v) for k, v in raw.get("jobs", {}).items()}

    def _save(self, entries: dict[str, PendingJob]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"jobs": {k: v.model_dump(mode="json") for k, v in entries.items()}}
        self.path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _dedupe(questions: list[ScreeningQuestion]) -> list[ScreeningQuestion]:
    seen: set[str] = set()
    out = []
    for question in questions:
        if question.key and question.key not in seen:
            seen.add(question.key)
            out.append(question)
    return out
