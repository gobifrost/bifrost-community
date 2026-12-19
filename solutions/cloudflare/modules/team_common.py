"""Shared validation helpers for Cloudflare team access."""

from __future__ import annotations

import re
from datetime import UTC, datetime

EMAIL_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
)
ROLE_NAME_RE = re.compile(r"[^\x00-\x1f\x7f]{1,120}")
MAX_ROLES_PER_MEMBER = 25


def normalize_email(value: object) -> str | None:
    """Return a normalized email address or None when invalid."""
    if not isinstance(value, str):
        return None
    email = value.strip().casefold()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        return None
    return email


def parse_role_names_csv(  # noqa: C901  validates and deduplicates role input
    raw: object, *, default: tuple[str, ...] = ()
) -> list[str]:
    """Parse comma-separated Cloudflare role names, or a list of names."""
    if raw is None or raw == "":
        values = list(default)
    elif isinstance(raw, str):
        values = raw.split(",")
    elif isinstance(raw, list):
        values = raw
    else:
        raise ValueError("Cloudflare role names must be comma-separated text.")
    names: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError("Cloudflare role names must be text.")
        name = " ".join(value.split())
        if not name or not ROLE_NAME_RE.fullmatch(name):
            if value.strip() == "" and len(values) == 1:
                continue
            raise ValueError("Cloudflare role names must be non-empty text.")
        folded = name.casefold()
        if folded not in seen:
            seen.add(folded)
            names.append(name)
    if not names:
        if default:
            names = list(default)
        else:
            raise ValueError("At least one Cloudflare role name is required.")
    if len(names) > MAX_ROLES_PER_MEMBER:
        raise ValueError(
            f"At most {MAX_ROLES_PER_MEMBER} Cloudflare role names are allowed."
        )
    return names


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
