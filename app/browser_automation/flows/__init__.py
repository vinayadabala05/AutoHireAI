"""Multi-step apply flows (job boards, Workday, generic company sites).

Importing this package registers every flow adapter in the portal registry.
"""

from app.browser_automation.flows.base import ApplyContext, FlowAdapter, FlowResult, FlowStatus
from app.browser_automation.flows.foundit import FounditAdapter
from app.browser_automation.flows.generic import ClassicFlowAdapter, GenericCompanySiteAdapter
from app.browser_automation.flows.indeed import IndeedAdapter
from app.browser_automation.flows.linkedin import LinkedInEasyApplyAdapter
from app.browser_automation.flows.naukri import NaukriAdapter
from app.browser_automation.flows.workday import WorkdayAdapter

__all__ = [
    "ApplyContext",
    "ClassicFlowAdapter",
    "FlowAdapter",
    "FlowResult",
    "FlowStatus",
    "FounditAdapter",
    "GenericCompanySiteAdapter",
    "IndeedAdapter",
    "LinkedInEasyApplyAdapter",
    "NaukriAdapter",
    "WorkdayAdapter",
]
