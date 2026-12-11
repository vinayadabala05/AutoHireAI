"""Cross-board de-duplication of one scan's jobs.

The same opening is routinely listed on LinkedIn, Naukri, Foundit, Indeed
(via JSearch) *and* the company's own ATS. `JobMonitor`'s duplicate check
only compares against jobs processed in earlier runs, so within one scan
those copies would each be scored and applied to. `dedupe_across_boards()`
collapses them to one job per normalized (title, company), keeping the copy
that is easiest and most reliable to apply through:

1. a company ATS / career-site board (Greenhouse, Lever, Workday, ...),
2. otherwise a copy whose `apply_url` points at the company's own site,
3. otherwise a board-native easy apply,
4. otherwise the first copy seen.

The kept job records the other copies in `metadata["also_on"]`.
"""

import re
from urllib.parse import urlparse

from app.job_discovery.models import DiscoveredJob

COMPANY_BOARDS = frozenset(
    {"greenhouse", "lever", "ashby", "workable", "workday", "smartrecruiters", "company_site"}
)
AGGREGATOR_DOMAINS = (
    "linkedin.com",
    "naukri.com",
    "foundit.in",
    "foundit.sg",
    "monsterindia.com",
    "unstop.com",
    "indeed.com",
    "glassdoor.",
    "ziprecruiter.com",
    "adzuna.",
    "google.com",
    "rapidapi.com",
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_COMPANY_SUFFIXES = frozenset(
    {"pvt", "private", "ltd", "limited", "inc", "llc", "llp", "corp", "corporation", "co", "plc"}
)


def _normalize(text: str) -> list[str]:
    return _NON_ALNUM.sub(" ", text.lower()).split()


def job_key(job: DiscoveredJob) -> tuple[str, str]:
    title = " ".join(_normalize(job.title))
    company = " ".join(t for t in _normalize(job.company) if t not in _COMPANY_SUFFIXES)
    return title, company


def is_direct_company_url(url: str | None) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    if not host:
        return False
    return not any(domain in host for domain in AGGREGATOR_DOMAINS)


def preference(job: DiscoveredJob) -> int:
    board = str(job.metadata.get("board") or "")
    if board in COMPANY_BOARDS:
        return 3
    if is_direct_company_url(job.metadata.get("apply_url")):
        return 2
    if job.metadata.get("easy_apply"):
        return 1
    return 0


def dedupe_across_boards(jobs: list[DiscoveredJob]) -> list[DiscoveredJob]:
    """One job per normalized (title, company), preferring a direct company apply."""
    groups: dict[tuple[str, str], list[DiscoveredJob]] = {}
    for job in jobs:
        groups.setdefault(job_key(job), []).append(job)

    unique: list[DiscoveredJob] = []
    for copies in groups.values():
        if len(copies) == 1:
            unique.append(copies[0])
            continue
        best = max(copies, key=preference)  # max() keeps the first on ties
        others = [c for c in copies if c is not best]
        update: dict[str, object] = {
            "metadata": {
                **best.metadata,
                "also_on": [
                    {
                        "board": c.metadata.get("board"),
                        "url": c.source_url,
                        "apply_url": c.metadata.get("apply_url"),
                    }
                    for c in others
                ],
            }
        }
        richest = max(copies, key=lambda c: len(c.description))
        if len(best.description) < 200 <= len(richest.description):
            # e.g. a description-less search card kept for its direct apply link
            update.update(description=richest.description, skills=richest.skills or best.skills)
        unique.append(best.model_copy(update=update))
    return unique
