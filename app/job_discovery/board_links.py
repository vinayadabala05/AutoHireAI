"""Understand career-site links people paste into the setup page.

People naturally paste a link (`https://boards.greenhouse.io/stripe`) where a
board token (`stripe`) is expected, or paste a company's own careers website
(`https://careers.tcs.com/`) under a platform it doesn't use. This module

* turns a platform link into the token the provider needs, and
* explains, in plain words, why an entry cannot work.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from app.job_discovery.models import JobProviderName

P = JobProviderName

# Hosts of each hosted job-board platform. The first path segment after the
# host (or after the given API prefix) is the company's token.
PLATFORM_HOSTS: dict[JobProviderName, dict[str, tuple[str, ...]]] = {
    P.GREENHOUSE: {
        "boards.greenhouse.io": (),
        "job-boards.greenhouse.io": (),
        "job-boards.eu.greenhouse.io": (),
        "boards.eu.greenhouse.io": (),
        "boards-api.greenhouse.io": ("v1", "boards"),
    },
    P.LEVER: {
        "jobs.lever.co": (),
        "jobs.eu.lever.co": (),
        "api.lever.co": ("v0", "postings"),
    },
    P.ASHBY: {
        "jobs.ashbyhq.com": (),
        "api.ashbyhq.com": ("posting-api", "job-board"),
    },
    P.WORKABLE: {
        "apply.workable.com": (),
    },
    P.SMARTRECRUITERS: {
        "jobs.smartrecruiters.com": (),
        "careers.smartrecruiters.com": (),
        "api.smartrecruiters.com": ("v1", "companies"),
    },
}
WORKDAY_SUFFIXES = (".myworkdayjobs.com", ".myworkdaysite.com")
EXAMPLES = {
    P.GREENHOUSE: "https://boards.greenhouse.io/stripe",
    P.LEVER: "https://jobs.lever.co/palantir",
    P.ASHBY: "https://jobs.ashbyhq.com/ramp",
    P.WORKABLE: "https://apply.workable.com/huggingface",
    P.SMARTRECRUITERS: "https://jobs.smartrecruiters.com/Visa",
    P.WORKDAY: "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
}
NAMES = {
    P.GREENHOUSE: "Greenhouse",
    P.LEVER: "Lever",
    P.ASHBY: "Ashby",
    P.WORKABLE: "Workable",
    P.SMARTRECRUITERS: "SmartRecruiters",
    P.WORKDAY: "Workday",
}
SUPPORTED = "Greenhouse, Lever, Ashby, Workable, SmartRecruiters or Workday"


def is_link(value: str) -> bool:
    value = value.strip().lower()
    return value.startswith(("http://", "https://", "www.")) or "/" in value or ".com" in value


def _split(value: str) -> tuple[str, list[str], str]:
    raw = value.strip()
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    segments = [s for s in parts.path.split("/") if s]
    return host, segments, parts.query


def platform_of(value: str) -> tuple[JobProviderName, str] | None:
    """`(provider, token)` for a link on a known platform, token may be ''."""
    host, segments, query = _split(value)
    if host.endswith(WORKDAY_SUFFIXES):
        return P.WORKDAY, value.strip()
    for provider, hosts in PLATFORM_HOSTS.items():
        if host in hosts:
            prefix = list(hosts[host])
            rest = segments[len(prefix) :] if segments[: len(prefix)] == prefix else segments
            token = rest[0] if rest else ""
            if provider is P.GREENHOUSE and token in ("embed", ""):
                token = (parse_qs(query).get("for") or [""])[0]
            return provider, token
    return None


def normalise_token(provider: JobProviderName, value: str) -> str:
    """`https://boards.greenhouse.io/stripe/jobs/1` -> `stripe`; anything else unchanged."""
    if provider is P.WORKDAY or not value or not is_link(value):
        return value
    found = platform_of(value)
    if found and found[0] is provider and found[1]:
        return found[1]
    return value


def setup_problem(provider: JobProviderName, token: str, url: str | None = None) -> str | None:
    """A plain-language reason this company entry cannot work, or None."""
    name = NAMES.get(provider, provider.value)
    value = (url or token or "").strip()
    if provider is P.WORKDAY:
        if not value:
            return f"Workday needs the career-site link, e.g. {EXAMPLES[P.WORKDAY]}."
        found = platform_of(value)
        if found is None or found[0] is not P.WORKDAY:
            return _not_on_platform(value, P.WORKDAY, found)
        _, segments, _ = _split(value)
        if not [s for s in segments if not _looks_like_locale(s)]:
            return (
                f"{value} is missing the career-site name after the address. Open the company's "
                f"job list and copy the full link, e.g. {EXAMPLES[P.WORKDAY]}."
            )
        return None
    if provider not in PLATFORM_HOSTS:
        return None
    if not value:
        return f"{name} needs the company's board name, e.g. {EXAMPLES[provider]}."
    if not is_link(value):
        return None  # a plain token such as `stripe`
    found = platform_of(value)
    if found is None or found[0] is not provider:
        return _not_on_platform(value, provider, found)
    if not found[1]:
        return (
            f"{value} is {name}'s own homepage, not a company. Add the company's part of the "
            f"link, e.g. {EXAMPLES[provider]}."
        )
    return None


def _not_on_platform(
    value: str, chosen: JobProviderName, found: tuple[JobProviderName, str] | None
) -> str:
    if found is not None:
        return (
            f"{value} is a {NAMES[found[0]]} link, but the system is set to {NAMES[chosen]}. "
            f"Choose {NAMES[found[0]]} for this company."
        )
    return (
        f"{value} is the company's own careers website, not a {NAMES[chosen]} board. "
        f"Auto Apply can read career sites that run on {SUPPORTED}. Open one of the company's "
        "job pages and look at the address: if it contains greenhouse.io, lever.co, "
        "ashbyhq.com, workable.com, smartrecruiters.com or myworkdayjobs.com, paste that link "
        "and choose the matching system. Otherwise find this company's jobs through a "
        "LinkedIn, Naukri or JSearch search instead."
    )


def _looks_like_locale(segment: str) -> bool:
    return len(segment) == 5 and segment[2] == "-" and segment[:2].isalpha()
