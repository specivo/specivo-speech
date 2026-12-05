"""Retention: how long each kind of data is kept, at three levels. Added in 0.2.0.

- **Deployment** (``RETENTION_*`` settings): a default per kind, and a cap
  (``RETENTION_*_MAX_*``) a tenant may lengthen it to.
- **Tenant** (``tenants.retention``, set by ``specivo-speech tenants set``): its own
  defaults, each at most the deployment's cap.
- **Request**: ``ttl_seconds`` on an upload, ``retention.transcript_days`` on a
  transcription; each at most the deployment's cap.

The kinds, by the name a tenant's setting and the stored job request use:

- ``source_hours``: an upload is kept this long after its last job ended (24 hours);
- ``output_days``: a conversion's or an edit's output, from when it was made (7 days);
- ``transcript_days``: a transcript, from when it was stored (30 days);
- ``job_days``: a job's record (without content), from when it ended (90 days).

``None`` (0 in a setting) means "kept until deleted". A cap of 0 means no cap; a
default of 0 needs a cap of 0 (keeping for ever is allowed only where the cap allows
it). Deletion receipts are kept ``RETENTION_RECEIPT_DAYS`` (365), a deployment setting
only. This module is pure: settings, tenant values and requests come in as arguments.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

HOUR = 3600
DAY = 86400

# The kinds and the seconds in one unit of each.
UNITS: dict[str, int] = {
    "source_hours": HOUR,
    "output_days": DAY,
    "transcript_days": DAY,
    "job_days": DAY,
}
KINDS = tuple(UNITS)


class RetentionTooLong(ValueError):
    """A value above the deployment's cap, or "keep" where a cap is set."""

    def __init__(self, kind: str, cap: int | None) -> None:
        self.kind = kind
        self.cap = cap
        unit = kind.rsplit("_", 1)[-1]
        limit = f"at most {cap} {unit}" if cap is not None else "any length"
        super().__init__(f"{kind}: the deployment allows {limit}; 0 (keep until deleted) only without a cap")


@dataclass(frozen=True, slots=True)
class Limit:
    """One kind at the deployment level, in its unit: the default and the cap (None: none)."""

    default: int | None
    cap: int | None

    def allows(self, value: int | None) -> bool:
        if self.cap is None:
            return True
        return value is not None and value <= self.cap


@dataclass(frozen=True, slots=True)
class Limits:
    """The deployment's defaults and caps, by kind."""

    by_kind: dict[str, Limit]
    receipt_days: int | None = 365

    @classmethod
    def configured(cls, pairs: Mapping[str, tuple[int, int]], receipt_days: int) -> Limits:
        """From the settings: (default, cap) per kind, 0 meaning "keep" and "no cap".
        A default beyond its cap (or 0 under a cap) raises ``ValueError``."""
        by_kind = {kind: Limit(default or None, cap or None) for kind, (default, cap) in pairs.items()}
        for kind, limit in by_kind.items():
            if not limit.allows(limit.default):
                raise ValueError(f"RETENTION_{kind.upper()}: at most its MAX (0 only when the MAX is 0)")
        return cls(by_kind, receipt_days or None)

    def check(self, kind: str, value: int | None) -> None:
        """Refuse a value a tenant or request may not set (``RetentionTooLong``)."""
        limit = self.by_kind[kind]
        if not limit.allows(value):
            raise RetentionTooLong(kind, limit.cap)

    def cap_secs(self, kind: str) -> int | None:
        cap = self.by_kind[kind].cap
        return None if cap is None else cap * UNITS[kind]


@dataclass(frozen=True, slots=True)
class Periods:
    """What applies to one tenant now, in each kind's unit (None: kept until deleted)."""

    source_hours: int | None
    output_days: int | None
    transcript_days: int | None
    job_days: int | None

    def secs(self, kind: str) -> int | None:
        value = getattr(self, kind)
        return None if value is None else value * UNITS[kind]


def _effective(limit: Limit, raw: Any) -> int | None:
    """A tenant's stored value (a whole number, 0: keep) or the default when it set
    none; never beyond the cap."""
    valid = isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0
    value = (raw or None) if valid else limit.default
    if limit.cap is not None and (value is None or value > limit.cap):
        return limit.cap
    return value


def resolve(limits: Limits, tenant_retention: Mapping[str, Any] | None) -> Periods:
    """The tenant's periods: its own value where it set one, else the deployment's
    default; never beyond the cap (a cap lowered after the tenant's value was set wins)."""
    given = tenant_retention or {}
    return Periods(**{kind: _effective(limit, given.get(kind)) for kind, limit in limits.by_kind.items()})


def tenant_setting(limits: Limits, kind: str, value: int) -> int:
    """A tenant's value to store (0: keep until deleted), checked against the cap."""
    if kind not in UNITS:
        raise ValueError(f"unknown retention kind {kind!r}; one of {', '.join(KINDS)}")
    if value < 0:
        raise ValueError(f"{kind}: 0 or more")
    limits.check(kind, value or None)
    return value


# The periods a job carries for what it makes (``request["expiry"]``), resolved when it
# was submitted: a later change of the tenant's settings does not change them.
JOB_KINDS = ("output_days", "transcript_days", "job_days")


def job_expiry(periods: Periods, **overrides: int | None) -> dict[str, int | None]:
    """``request["expiry"]`` of a new job: the tenant's periods, a request's own value
    (already checked against the cap) where it gave one."""
    values = {kind: getattr(periods, kind) for kind in JOB_KINDS}
    values.update({k: v for k, v in overrides.items() if v is not None})
    return values


def stored_secs(request: Mapping[str, Any] | None, kind: str) -> int | None:
    """Seconds of one kind from a job's stored request (None: keep until deleted, also
    for jobs submitted before 0.2.0, which carry none)."""
    expiry = (request or {}).get("expiry") or {}
    value = expiry.get(kind)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value * UNITS[kind]
