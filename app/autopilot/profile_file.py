"""Load a `CareerProfile` from a YAML/JSON file instead of the database.

`CareerProfileService` (Sprint 3.5) builds the profile from Postgres rows,
which is right for a multi-user platform but heavy for one person running
the autopilot locally. This loader accepts the exact same `CareerProfile`
shape, so the two sources are interchangeable downstream. `user_id` and
`generated_at` are filled in when the file omits them.
"""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from app.career_profile.models import CareerProfile


def load_profile(path: Path | str) -> CareerProfile:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"Career profile not found at '{path}'. "
            "Run `python -m app.autopilot init` to create a template."
        )
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return profile_from_dict(data)


def profile_from_dict(data: dict[str, Any]) -> CareerProfile:
    data = dict(data)
    email = str((data.get("personal_info") or {}).get("email", ""))
    data.setdefault("user_id", uuid.uuid5(uuid.NAMESPACE_URL, f"mailto:{email.lower()}"))
    data.setdefault("generated_at", datetime.now(UTC))
    return CareerProfile.model_validate(data)
