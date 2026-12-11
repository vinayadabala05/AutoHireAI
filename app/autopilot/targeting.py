"""Job-title targeting: only consider jobs that are actually the role you want.

Skill and keyword filters alone let unrelated roles through. A "Corporate
Accounting Analyst" description can mention SQL, and the ranking engine
gives a neutral skill score to postings that list no technical skills. The
title is the most reliable signal of what a job is, so the autopilot
requires it to match one of your `target_roles` and none of your
`exclude_title_keywords`.

Matching is word-based and order-independent: the target "backend engineer"
matches "Software Engineer, Backend (Payments)" because both words appear
in the title.
"""

import re
from collections.abc import Callable

from app.job_discovery.models import DiscoveredJob

_WORD = re.compile(r"[a-z0-9+#]+")


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def title_matches(title: str, target_roles: list[str], exclude_keywords: list[str]) -> bool:
    title_words = _words(title)
    if any(_words(keyword) and _words(keyword) <= title_words for keyword in exclude_keywords):
        return False
    if not target_roles:
        return True
    return any(_words(role) and _words(role) <= title_words for role in target_roles)


def build_title_rule(
    target_roles: list[str], exclude_keywords: list[str]
) -> Callable[[DiscoveredJob], bool]:
    def rule(job: DiscoveredJob) -> bool:
        return title_matches(job.title, target_roles, exclude_keywords)

    return rule
