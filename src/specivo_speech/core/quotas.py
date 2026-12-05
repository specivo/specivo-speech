"""A tenant's quotas (``tenants.quotas``, a JSON object): the names, their units and defaults.

A quota the tenant does not hold has the deployment's default: a setting
(``core.settings_limits.QuotaSettings``, ``TENANT_MAX_RUNNING_JOBS`` of the daemon), or
the constant ``DEFAULT_MAX_PRIORITY``. A tenant's own value wins, also when it is higher
than the default; 0 is "no limit" (except ``max_priority``, where 0 is the lowest).

Set with ``specivo-speech tenants set NAME --quota name=value`` (``default`` removes one)
or ``--max-priority N``. A stored value of the wrong type (only a hand edit of the table
makes one) counts as unset.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# The highest job priority a tenant may ask for (0 to 9; higher runs first). Above the
# default needs the operator: a tenant cannot put its jobs ahead of others' by itself.
MAX_PRIORITY = "max_priority"
DEFAULT_MAX_PRIORITY = 5
PRIORITY_RANGE = range(10)
TOP_PRIORITY = PRIORITY_RANGE[-1]

REQUESTS_PER_MINUTE = "requests_per_minute"
MAX_QUEUED_JOBS = "max_queued_jobs"
MAX_QUEUED_AUDIO_HOURS = "max_queued_audio_hours"
MAX_RUNNING_JOBS = "max_running_jobs"
AUDIO_HOURS_PER_DAY = "audio_hours_per_day"
AUDIO_HOURS_PER_MONTH = "audio_hours_per_month"
RECOGNIZE_SECONDS_PER_DAY = "recognize_seconds_per_day"
STORAGE_GB = "storage_gb"

# The largest value a limit may have (a bound against typing errors, not a policy).
LIMIT_MAX = 1_000_000_000


@dataclass(frozen=True)
class Quota:
    """One quota: its name in ``tenants.quotas``, the settings field of its deployment
    default (None: ``DEFAULT_MAX_PRIORITY``), whether only whole numbers are allowed, and
    what it limits (for ``tenants set --help`` and ``tenants show``)."""

    name: str
    field: str | None
    integer: bool
    text: str


QUOTAS: dict[str, Quota] = {
    q.name: q
    for q in (
        Quota(MAX_PRIORITY, None, True, "highest job priority the tenant may ask for, 0 to 9"),
        Quota(REQUESTS_PER_MINUTE, "tenant_requests_per_minute", True, "API requests per minute, all keys together"),
        Quota(MAX_QUEUED_JOBS, "tenant_max_queued_jobs", True, "jobs queued at once"),
        Quota(MAX_QUEUED_AUDIO_HOURS, "tenant_max_queued_audio_hours", False, "audio hours queued at once"),
        Quota(MAX_RUNNING_JOBS, "tenant_max_running_jobs", True, "jobs running at once in each pool"),
        Quota(AUDIO_HOURS_PER_DAY, "tenant_audio_hours_per_day", False, "batch audio hours per UTC day"),
        Quota(AUDIO_HOURS_PER_MONTH, "tenant_audio_hours_per_month", False, "batch audio hours per UTC month"),
        Quota(RECOGNIZE_SECONDS_PER_DAY, "tenant_recognize_seconds_per_day", True, "recognize seconds per UTC day"),
        Quota(STORAGE_GB, "tenant_storage_gb", False, "stored files in GB (10^9 bytes)"),
    )
}


def own_value(quotas: Mapping[str, Any] | None, name: str) -> float | None:
    """The tenant's own value of a quota, or None when it holds none (or a malformed one)."""
    value = (quotas or {}).get(name)
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= LIMIT_MAX:
        return None
    if name == MAX_PRIORITY and value not in PRIORITY_RANGE:
        return None
    return value


def limit(quotas: Mapping[str, Any] | None, name: str, settings: Any) -> float:
    """The quota that applies to the tenant: its own value, else the deployment's default
    (``settings``: any settings object; a default it does not carry is 0, no limit)."""
    own = own_value(quotas, name)
    if own is not None:
        return own
    quota = QUOTAS[name]
    if quota.field is None:
        return DEFAULT_MAX_PRIORITY
    return getattr(settings, quota.field, 0) or 0


def max_priority(quotas: Mapping[str, Any] | None) -> int:
    value = own_value(quotas, MAX_PRIORITY)
    return int(value) if value is not None else DEFAULT_MAX_PRIORITY


def aged_priority(priority: int, waited_secs: float, aging_secs: float) -> int:
    """A queued job's effective priority: one more for every ``aging_secs`` it has been
    claimable (``waited_secs``, on the database's clock), at most ``TOP_PRIORITY``; 0 or
    less ``aging_secs``: no ageing."""
    if aging_secs <= 0:
        return priority
    return min(TOP_PRIORITY, priority + int(max(0.0, waited_secs) // aging_secs))


def parse(name: str, text: str) -> int | float | None:
    """A value given on the command line: None for ``default`` (remove the tenant's own
    value). ``ValueError`` names what is allowed."""
    quota = QUOTAS.get(name)
    if quota is None:
        raise ValueError(f"unknown quota {name!r}; known: {', '.join(QUOTAS)}")
    raw = text.strip().lower()
    if raw == "default":
        return None
    try:
        value: int | float = int(raw) if quota.integer else float(raw)
    except ValueError:
        kind = "a whole number" if quota.integer else "a number"
        raise ValueError(f"{name} must be {kind} or 'default'") from None
    if name == MAX_PRIORITY and value not in PRIORITY_RANGE:
        raise ValueError(f"{name} must be 0 to 9 or 'default'")
    if not 0 <= value <= LIMIT_MAX or value != value:  # NaN fails the last test
        raise ValueError(f"{name} must be between 0 and {LIMIT_MAX}")
    return value
