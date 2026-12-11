"""Concrete job board provider implementations.

Importing this package registers every built-in provider with the registry
in `providers/base.py` via the `@register_provider` decorator on each
class. Adding a board means adding one new module here (subclassing
`BaseJobProvider`, or `ResilientJobProvider` for paged / fail-soft boards,
decorated with `@register_provider`) and one import line below - no other
module in `app.job_discovery` changes.

Company boards (one company each): Greenhouse, Lever, Ashby, Workable,
Workday, SmartRecruiters. Keyword-search boards: LinkedIn (guest search),
Naukri, Foundit, Unstop, JSearch (Google for Jobs: Indeed, Glassdoor,
ZipRecruiter, ...), Adzuna.
"""

from app.job_discovery.models import JobProviderName
from app.job_discovery.providers.adzuna import AdzunaProvider
from app.job_discovery.providers.ashby import AshbyProvider
from app.job_discovery.providers.base import BaseJobProvider
from app.job_discovery.providers.foundit import FounditProvider
from app.job_discovery.providers.greenhouse import GreenhouseProvider
from app.job_discovery.providers.jsearch import JSearchProvider
from app.job_discovery.providers.lever import LeverProvider
from app.job_discovery.providers.linkedin import LinkedInProvider
from app.job_discovery.providers.naukri import NaukriProvider
from app.job_discovery.providers.search_base import ResilientJobProvider
from app.job_discovery.providers.smartrecruiters import SmartRecruitersProvider
from app.job_discovery.providers.unstop import UnstopProvider
from app.job_discovery.providers.workable import WorkableProvider
from app.job_discovery.providers.workday import WorkdayProvider

# Providers that search a whole job board by keyword (used by
# `AutopilotConfig.searches`), as opposed to one company's board.
SEARCH_PROVIDERS: frozenset[JobProviderName] = frozenset(
    {
        JobProviderName.LINKEDIN,
        JobProviderName.NAUKRI,
        JobProviderName.FOUNDIT,
        JobProviderName.UNSTOP,
        JobProviderName.JSEARCH,
        JobProviderName.ADZUNA,
    }
)

__all__ = [
    "SEARCH_PROVIDERS",
    "AdzunaProvider",
    "AshbyProvider",
    "BaseJobProvider",
    "FounditProvider",
    "GreenhouseProvider",
    "JSearchProvider",
    "JobProviderName",
    "LeverProvider",
    "LinkedInProvider",
    "NaukriProvider",
    "ResilientJobProvider",
    "SmartRecruitersProvider",
    "UnstopProvider",
    "WorkableProvider",
    "WorkdayProvider",
]
