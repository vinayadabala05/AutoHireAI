"""Job Discovery Engine.

Fetches job postings from Greenhouse, Lever, Ashby, and Workable job
boards, deduplicates and filters them, and ranks them 0-100 against a
`CareerProfile` (Sprint 3.5) and `ResumeBlueprint` (Sprint 3).
`JobDiscoveryService` is the single entrypoint callers should use.

Also reads Workday and SmartRecruiters company boards, and keyword searches
on LinkedIn (public guest search), Naukri, Foundit, Unstop, JSearch (Google
for Jobs: Indeed, Glassdoor, ...) and Adzuna. No browser automation and no
login: plain HTTP only. See `docs/job_discovery.md`.
"""

from app.job_discovery.exceptions import (
    InvalidJobPayloadError,
    JobDiscoveryError,
    ProviderFetchError,
    ProviderNotFoundError,
)
from app.job_discovery.models import (
    DeduplicationResult,
    DiscoveredJob,
    JobFilterCriteria,
    JobProviderName,
    JobRankingExplanation,
    JobRankingResult,
    JobSearchPreferences,
    JobSearchQuery,
    PollingRegistration,
)
from app.job_discovery.service import JobDiscoveryService

__all__ = [
    "DeduplicationResult",
    "DiscoveredJob",
    "InvalidJobPayloadError",
    "JobDiscoveryError",
    "JobDiscoveryService",
    "JobFilterCriteria",
    "JobProviderName",
    "JobRankingExplanation",
    "JobRankingResult",
    "JobSearchPreferences",
    "JobSearchQuery",
    "PollingRegistration",
    "ProviderFetchError",
    "ProviderNotFoundError",
]
