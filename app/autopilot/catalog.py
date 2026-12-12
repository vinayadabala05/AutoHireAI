"""The job catalog behind the dashboard's Jobs page.

The ledger (`history.jsonl`) only knows jobs that were processed. The
dashboard also needs the jobs that matched but are still waiting for you to
press Apply, with everything needed to show and apply to them later: board,
apply URL, description, match score and reasons. This module keeps those in
one JSON file (`<data_dir>/catalog.json`), keyed by the same content hash the
ledger uses, and joins them with the ledger, the saved application folders
(ATS reports, resumes) and the browser layer's statuses at read time.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from app.job_discovery.deduplication import content_hash
from app.job_discovery.models import DiscoveredJob
from app.job_monitoring.history import MonitoringHistoryStore

_MAX_ENTRIES = 2000


class CatalogEntry(BaseModel):
    id: str
    title: str
    company: str
    location: str | None = None
    board: str = "other"
    url: str
    apply_url: str | None = None
    easy_apply: bool = False
    also_on: list[dict[str, Any]] = Field(default_factory=list)
    score: float = 0.0
    decision: str = "skip"
    reasons: list[str] = Field(default_factory=list)
    posted_date: datetime | None = None
    discovered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    job: dict[str, Any]
    """The full `DiscoveredJob`, so a later Apply needs no new search."""

    status_override: str | None = None
    """Set by the dispatcher for states the ledger has no word for
    (needs_answers, needs_reconnect, blocked, review, ...)."""

    status_detail: str | None = None

    def discovered_job(self) -> DiscoveredJob:
        return DiscoveredJob.model_validate(self.job)


MIN_DESCRIPTION_CHARS = 20  # boards that throttle send nothing at all
NO_DESCRIPTION_REASON = (
    "No job description yet, so fit can't be checked. It is fetched again when you "
    "tailor or apply."
)


class MissingDescriptionError(ValueError):
    """The board never sent this job's description."""


def has_description(job: DiscoveredJob) -> bool:
    return len((job.description or "").strip()) >= MIN_DESCRIPTION_CHARS


def _described(entry: "CatalogEntry") -> bool:
    return len(str((entry.job or {}).get("description") or "").strip()) >= MIN_DESCRIPTION_CHARS


def _undescribed_override(entry: "CatalogEntry") -> dict[str, Any]:
    """Entries saved before the description rule: never shown or picked as APPLY."""
    if _described(entry) or entry.decision != "apply":
        return {}
    return {"decision": "review", "reasons": [NO_DESCRIPTION_REASON, *entry.reasons]}


def entry_from_job(
    job: DiscoveredJob, *, score: float, decision: str, reasons: list[str]
) -> CatalogEntry:
    meta = job.metadata or {}
    return CatalogEntry(
        id=content_hash(job),
        title=job.title,
        company=job.company,
        location=job.location,
        board=str(meta.get("board") or "other"),
        url=job.source_url,
        apply_url=meta.get("apply_url") or job.source_url,
        easy_apply=bool(meta.get("easy_apply")),
        also_on=list(meta.get("also_on") or []),
        score=round(float(score), 1),
        decision=str(decision),
        reasons=list(reasons),
        posted_date=job.posted_date,
        job=job.model_dump(mode="json"),
    )


class JobCatalog:
    def __init__(self, data_dir: Path, history_path: Path, applications_dir: Path) -> None:
        self.path = Path(data_dir) / "catalog.json"
        self.history_path = history_path
        self.applications_dir = applications_dir

    # ------------------------------------------------------------------ storage
    def _load(self) -> dict[str, CatalogEntry]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Job catalog unreadable ({}); starting empty.", exc)
            return {}
        out: dict[str, CatalogEntry] = {}
        for item in raw if isinstance(raw, list) else []:
            try:
                entry = CatalogEntry.model_validate(item)
                out[entry.id] = entry
            except Exception:  # noqa: BLE001 - one bad row must not hide the rest
                continue
        return out

    def _save(self, entries: dict[str, CatalogEntry]) -> None:
        items = sorted(entries.values(), key=lambda e: e.discovered_at, reverse=True)
        items = items[:_MAX_ENTRIES]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([e.model_dump(mode="json") for e in items], ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def upsert(self, new_entries: list[CatalogEntry]) -> tuple[int, int]:
        """Add or refresh entries; returns (total given, how many were new)."""
        entries = self._load()
        added = 0
        for entry in new_entries:
            old = entries.get(entry.id)
            if old is None:
                added += 1
            else:
                entry.discovered_at = old.discovered_at
                entry.status_override = old.status_override
                entry.status_detail = old.status_detail
            entries[entry.id] = entry
        self._save(entries)
        return len(new_entries), added

    def get(self, job_id: str) -> CatalogEntry | None:
        return self._load().get(job_id)

    def set_status(self, job_id: str, status: str | None, detail: str | None = None) -> None:
        entries = self._load()
        entry = entries.get(job_id)
        if entry is None:
            return
        entry.status_override = status
        entry.status_detail = detail
        self._save(entries)

    # ------------------------------------------------------------------ joins
    def _ledger(self) -> dict[str, Any]:
        by_key: dict[str, Any] = {}
        store = MonitoringHistoryStore(self.history_path)
        for processed in store.recent(100000):
            by_key[processed.content_hash] = processed
            by_key[processed.source_url.strip().lower()] = processed
        return by_key

    def _folders(self) -> dict[str, Path]:
        """source_url (lower-cased) -> application folder, from each job.json."""
        out: dict[str, Path] = {}
        if not self.applications_dir.exists():
            return out
        for job_json in self.applications_dir.glob("*/job.json"):
            try:
                data = json.loads(job_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            url = str(data.get("posting_url") or data.get("source_url") or "").strip().lower()
            if url:
                out[url] = job_json.parent
        return out

    def folder_for(self, entry: CatalogEntry) -> Path | None:
        return self._folders().get(entry.url.strip().lower())

    @staticmethod
    def ats_for(folder: Path | None) -> dict[str, Any] | None:
        if folder is None:
            return None
        path = folder / "ats_report.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _status(self, entry: CatalogEntry, ledger: dict[str, Any], folder: Path | None) -> str:
        processed = ledger.get(entry.id) or ledger.get(entry.url.strip().lower())
        if entry.status_override:
            return entry.status_override
        if processed is not None:
            outcome = getattr(processed.outcome, "value", str(processed.outcome))
            sub = getattr(processed.submission_status, "value", processed.submission_status)
            if outcome == "submitted":
                return "submitted" if sub in (None, "submitted", "success") else str(sub)
            if outcome == "skipped" and (processed.detail or "").startswith("Dry run"):
                return "prepared"
            if sub and sub not in ("pending", "in_progress"):
                return str(sub)
            return outcome
        return "prepared" if folder is not None else "new"

    def list(self) -> list[dict[str, Any]]:
        entries = self._load()
        ledger = self._ledger()
        folders = self._folders()
        rows = []
        for entry in entries.values():
            folder = folders.get(entry.url.strip().lower())
            ats = self.ats_for(folder) if _described(entry) else None
            rows.append(
                {
                    **entry.model_dump(mode="json", exclude={"job"}),
                    **_undescribed_override(entry),
                    "status": self._status(entry, ledger, folder),
                    "ats_score": ats.get("score") if ats else None,
                }
            )
        rows.sort(key=lambda r: r["ats_score"] or r["score"] or 0, reverse=True)
        return rows

    def detail(self, job_id: str) -> dict[str, Any] | None:
        entry = self.get(job_id)
        if entry is None:
            return None
        folder = self.folder_for(entry)
        ledger = self._ledger()
        # an ATS score against an empty description is meaningless: don't show one
        ats = self.ats_for(folder) if _described(entry) else None
        row = {
            **entry.model_dump(mode="json", exclude={"job"}),
            **_undescribed_override(entry),
            "description": entry.job.get("description", ""),
            "status": self._status(entry, ledger, folder),
            "ats_score": ats.get("score") if ats else None,
            "ats": _ats_for_web(ats),
            "folder": folder.name if folder else None,
        }
        return row


def _ats_for_web(report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Flatten ats_report.json into the shape the dashboard renders."""
    if not report:
        return None
    breakdown = dict(report.get("breakdown") or {})
    breakdown.pop("weights", None)
    missing = report.get("missing_keywords") or {}
    natural = report.get("naturalness")
    if isinstance(natural, dict):
        natural = natural.get("score")
    return {
        "score": report.get("score", 0),
        "target_score": report.get("target_score"),
        "target_met": bool(report.get("target_met")),
        "reason": report.get("reason"),
        "breakdown": {
            k: (v.get("score", 0) if isinstance(v, dict) else v)
            for k, v in breakdown.items()
            if isinstance(v, (int, float, dict))
        },
        "naturalness": natural,
        "matched_keywords": report.get("matched_keywords") or [],
        "missing_but_in_profile": missing.get("on_profile_not_on_resume") or [],
        "missing_not_in_profile": missing.get("not_in_profile") or [],
        "fixes": report.get("fixes") or [],
    }
