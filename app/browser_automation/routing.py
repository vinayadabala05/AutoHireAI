"""Which adapter applies to a job, and at which URL.

Inputs (the job-discovery contract):

- `job.metadata["board"]`: where the job was found - linkedin, naukri,
  foundit, unstop, indeed, glassdoor, ziprecruiter, adzuna, workday,
  smartrecruiters, greenhouse, lever, ashby, workable, company_site, other.
- `job.metadata["apply_url"]`: the employer's own application URL, if known.
- `job.metadata["easy_apply"]`: LinkedIn Easy Apply / board-native apply.
- the URL host (myworkdayjobs.com -> workday, greenhouse.io -> greenhouse...).

Rules: a board-native apply (Easy Apply, Naukri/Foundit/Indeed apply) uses
that board's adapter with your logged-in session. When the board only
links out (`easy_apply` false with an external `apply_url`), the external
URL is routed by host instead (company ATS adapter, or the generic one).
"""

from dataclasses import dataclass
from urllib.parse import urlparse

from app.browser_automation.models import PortalType
from app.job_discovery.models import DiscoveredJob

# host suffix -> portal. Checked in order.
HOST_PORTALS: list[tuple[str, PortalType]] = [
    ("linkedin.com", PortalType.LINKEDIN),
    ("naukri.com", PortalType.NAUKRI),
    ("foundit.in", PortalType.FOUNDIT),
    ("foundit.sg", PortalType.FOUNDIT),
    ("foundit.my", PortalType.FOUNDIT),
    ("monsterindia.com", PortalType.FOUNDIT),
    ("indeed.com", PortalType.INDEED),
    ("myworkdayjobs.com", PortalType.WORKDAY),
    ("myworkdaysite.com", PortalType.WORKDAY),
    ("greenhouse.io", PortalType.GREENHOUSE),
    ("lever.co", PortalType.LEVER),
    ("ashbyhq.com", PortalType.ASHBY),
]

BOARD_PORTALS: dict[str, PortalType] = {
    "linkedin": PortalType.LINKEDIN,
    "naukri": PortalType.NAUKRI,
    "foundit": PortalType.FOUNDIT,
    "indeed": PortalType.INDEED,
    "workday": PortalType.WORKDAY,
    "greenhouse": PortalType.GREENHOUSE,
    "lever": PortalType.LEVER,
    "ashby": PortalType.ASHBY,
}

# portal -> board whose logged-in session it needs (and whose safety limits apply)
PORTAL_SESSION_BOARD: dict[PortalType, str] = {
    PortalType.LINKEDIN: "linkedin",
    PortalType.NAUKRI: "naukri",
    PortalType.INDEED: "indeed",
    PortalType.FOUNDIT: "foundit",
}

CLASSIC_PORTALS = frozenset({PortalType.GREENHOUSE, PortalType.LEVER, PortalType.ASHBY})
LEGACY_PROVIDER_KEY = "autopilot_provider"


@dataclass(frozen=True)
class Route:
    portal: PortalType
    url: str
    board: str | None
    """Where the job was found (metadata["board"]), for caps/modes/logging."""
    session: str | None = None
    """Explicit session board (e.g. glassdoor pages filled by the generic adapter)."""

    @property
    def session_board(self) -> str | None:
        return self.session or PORTAL_SESSION_BOARD.get(self.portal)

    @property
    def safety_board(self) -> str | None:
        """Board whose daily cap / back-off / mode applies."""
        return self.session_board or ("workday" if self.portal is PortalType.WORKDAY else None)


def portal_for_url(url: str | None) -> PortalType | None:
    host = (urlparse(url or "").hostname or "").lower()
    if not host:
        return None
    for suffix, portal in HOST_PORTALS:
        if host == suffix or host.endswith("." + suffix):
            return portal
    # country sites: in.indeed.com is covered above; indeed.co.in / indeed.co.uk etc.
    if host.startswith("indeed.") or ".indeed." in host:
        return PortalType.INDEED
    return None


def _board(job: DiscoveredJob) -> str | None:
    board = job.metadata.get("board")
    if isinstance(board, str) and board.strip():
        return board.strip().lower()
    return None


def route_url(url: str, board: str | None = None, *, generic: bool = True) -> Route | None:
    """Route a bare URL (e.g. an external apply link a board handed over)."""
    portal = portal_for_url(url)
    if portal is None:
        return Route(PortalType.GENERIC, url, board) if generic else None
    return Route(portal, url, board)


def route_job(job: DiscoveredJob, *, generic_sites: bool = True) -> Route | None:
    """The adapter + URL to apply to `job` with, or `None` when there is none.

    Jobs without `metadata["board"]` (the original company-board providers)
    keep their old behaviour: unknown hosts are not auto-applied.
    """
    board = _board(job)
    apply_url = job.metadata.get("apply_url")
    apply_url = apply_url if isinstance(apply_url, str) and apply_url.strip() else None
    easy_apply = job.metadata.get("easy_apply")

    if board is None:
        legacy = job.metadata.get(LEGACY_PROVIDER_KEY)
        if isinstance(legacy, str) and legacy in BOARD_PORTALS:
            return Route(BOARD_PORTALS[legacy], job.source_url, legacy)
        url = apply_url or job.source_url
        portal = portal_for_url(url)
        return Route(portal, url, None) if portal is not None else None

    board_portal = BOARD_PORTALS.get(board)
    source_portal = portal_for_url(job.source_url)
    external_portal = portal_for_url(apply_url) if apply_url else None
    apply_is_external = bool(apply_url) and external_portal != (board_portal or source_portal)

    if board_portal in PORTAL_SESSION_BOARD:
        # Job boards: native apply unless the board explicitly links out.
        if apply_url and apply_is_external and easy_apply is not True:
            return route_url(apply_url, board, generic=generic_sites)
        return Route(board_portal, job.source_url, board)

    # ATS / aggregator / company site: prefer the real application URL.
    url = apply_url or job.source_url
    portal = portal_for_url(url) or board_portal
    if portal is not None:
        return Route(portal, url, board)
    if not generic_sites:
        return None
    on_glassdoor = "glassdoor." in (urlparse(url).hostname or "")
    return Route(PortalType.GENERIC, url, board, session="glassdoor" if on_glassdoor else None)
