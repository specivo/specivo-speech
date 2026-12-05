"""Admission control and quotas: whether a new job, an upload or a recognize call may start.

Checked in the transaction that inserts the job (or the file), with the tenant's row
locked (``tenants.get_own(lock=True)``), so a tenant's submissions are counted one after
the other and a limit is never passed by requests at the same moment. Each limit is
the tenant's own quota or the deployment's default (``core.quotas``); 0 is no limit.

- ``max_queued_jobs``, ``max_queued_audio_hours`` (the tenant's queued jobs) and
  ``POOL_MAX_QUEUED_HOURS`` (every tenant's queued audio in a pool the job enters):
  429 ``queue_full``.
- ``audio_hours_per_day`` and ``audio_hours_per_month`` (batch audio: usage records since
  the UTC day or month began, plus every queued or running job): 429 ``quota_exceeded``.
- ``recognize_seconds_per_day`` (``POST /v1/recognize``, usage since the UTC day began):
  429 ``quota_exceeded``.
- ``storage_gb`` (the tenant's stored files plus the upload): 413 ``too_large`` with
  ``details.quota``.

A job's audio is known at submit only when its input was probed; otherwise it counts as
the input's size at ``MEDIA_MIN_BITRATE_KBPS`` (at most ``MEDIA_MAX_DURATION_SECS``), an
upper bound that the prepare stage replaces with the probed duration. 429s carry
``Retry-After``: ``QUEUE_FULL_RETRY_AFTER_SECS`` for ``queue_full``, the seconds until the
next UTC day or month for ``quota_exceeded``. ``details`` names the quota, its limit and
what is used (``quota``, ``limit``, ``used``, ``unit``).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.core import quotas
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import clock, consumption, tenants
from specivo_speech.store.repos.consumption import Period
from specivo_speech.store.rows import FileRow, TenantRow

HOUR_MS = 3_600_000
GB = 1_000_000_000

_PERIODS: tuple[tuple[str, Period], ...] = (
    (quotas.AUDIO_HOURS_PER_DAY, "day"),
    (quotas.AUDIO_HOURS_PER_MONTH, "month"),
)


@dataclass(frozen=True)
class Exceeded:
    """One limit a request would pass."""

    quota: str
    limit: float
    used: float
    unit: str

    def details(self) -> dict[str, Any]:
        return {"quota": self.quota, "limit": self.limit, "used": self.used, "unit": self.unit}


def _hours(ms: int) -> float:
    return round(ms / HOUR_MS, 3)


def queue_full(exceeded: Exceeded, settings: Settings) -> ApiError:
    message = f"The queue is full ({exceeded.quota}); retry later."
    return ApiError(
        429,
        ErrorCode.QUEUE_FULL,
        message,
        retryable=True,
        details=exceeded.details(),
        headers={"Retry-After": str(settings.queue_full_retry_after_secs)},
    )


def quota_exceeded(conn: Connection, exceeded: Exceeded, period: Period) -> ApiError:
    wait = (clock.next_period(conn, period) - clock.now(conn)).total_seconds()
    message = f"The quota {exceeded.quota} is used up until the next UTC {period}."
    return ApiError(
        429,
        ErrorCode.QUOTA_EXCEEDED,
        message,
        retryable=True,
        details=exceeded.details(),
        headers={"Retry-After": str(max(1, math.ceil(wait)))},
    )


# -- the audio of a new job ----------------------------------------------------------


def estimated_audio_ms(file: FileRow, settings: Settings) -> int | None:
    """The input's probed duration, or its size at the lowest bit rate (an upper bound,
    as long as the media worker gives it at most); None without either."""
    media = file.media or {}
    duration = media.get("duration_ms")
    if isinstance(duration, int) and not isinstance(duration, bool) and not media.get("duration_estimated"):
        return duration
    if not file.bytes:
        return None
    secs = min(settings.media_max_duration_secs, file.bytes / (settings.media_min_bitrate_kbps * 125))
    return int(secs * 1000)


# -- jobs ------------------------------------------------------------------------------


def _queue_limits(
    conn: Connection, tenant: TenantContext, own: TenantRow | None, settings: Settings, audio_ms: int
) -> Exceeded | None:
    held = own.quotas if own else None
    found = consumption.open_jobs(conn, tenant)
    max_jobs = quotas.limit(held, quotas.MAX_QUEUED_JOBS, settings)
    if max_jobs and found.queued_jobs + 1 > max_jobs:
        return Exceeded(quotas.MAX_QUEUED_JOBS, max_jobs, found.queued_jobs, "jobs")
    max_hours = quotas.limit(held, quotas.MAX_QUEUED_AUDIO_HOURS, settings)
    if max_hours and found.queued_audio_ms + audio_ms > max_hours * HOUR_MS:
        return Exceeded(quotas.MAX_QUEUED_AUDIO_HOURS, max_hours, _hours(found.queued_audio_ms), "hours")
    return None


def _pool_ceiling(conn: Connection, settings: Settings, pools: Sequence[str], audio_ms: int) -> Exceeded | None:
    ceiling = settings.pool_max_queued_hours
    if not ceiling:
        return None
    for pool in pools:
        queued = consumption.pool_queued_audio_ms(conn, pool)
        if queued + audio_ms > ceiling * HOUR_MS:
            return Exceeded("pool_max_queued_hours", ceiling, _hours(queued), "hours")
    return None


def _period_quotas(
    conn: Connection, tenant: TenantContext, own: TenantRow | None, settings: Settings, audio_ms: int
) -> tuple[Exceeded, Period] | None:
    held = own.quotas if own else None
    open_ms: int | None = None
    for name, period in _PERIODS:
        hours = quotas.limit(held, name, settings)
        if not hours:
            continue
        if open_ms is None:
            open_ms = consumption.open_jobs(conn, tenant).open_audio_ms
        used = consumption.used_audio_ms(conn, tenant, period, recognize=False) + open_ms
        if used + audio_ms > hours * HOUR_MS:
            return Exceeded(name, hours, _hours(used), "hours"), period
    return None


def admit(
    conn: Connection, tenant: TenantContext, settings: Settings, *, pools: Sequence[str], audio_ms: int | None
) -> TenantRow | None:
    """Admit a new job of ``audio_ms`` (None: unknown, counts 0) that enters ``pools``,
    or raise its 429. Locks the tenant's row; returns it (its quotas, default language)."""
    own = tenants.get_own(conn, tenant, lock=True)
    audio = audio_ms or 0
    exceeded = _queue_limits(conn, tenant, own, settings, audio) or _pool_ceiling(conn, settings, pools, audio)
    if exceeded is not None:
        raise queue_full(exceeded, settings)
    over = _period_quotas(conn, tenant, own, settings, audio)
    if over is not None:
        raise quota_exceeded(conn, *over)
    return own


# -- storage -----------------------------------------------------------------------------


def check_storage(conn: Connection, tenant: TenantContext, settings: Settings, adding: int) -> None:
    """Refuse an upload of ``adding`` bytes that would take the tenant past ``storage_gb``
    (413 ``too_large`` with ``details.quota``). Locks the tenant's row."""
    own = tenants.get_own(conn, tenant, lock=True)
    limit_gb = quotas.limit(own.quotas if own else None, quotas.STORAGE_GB, settings)
    if not limit_gb:
        return
    used = consumption.storage_bytes(conn, tenant)
    if used + adding > limit_gb * GB:
        exceeded = Exceeded(quotas.STORAGE_GB, limit_gb, round(used / GB, 3), "gb")
        message = "The upload would pass this tenant's storage quota; delete files first."
        raise ApiError(413, ErrorCode.TOO_LARGE, message, details=exceeded.details())


# -- recognize ---------------------------------------------------------------------------


def check_recognize(conn: Connection, tenant: TenantContext, held: Any, settings: Any) -> None:
    """Refuse a recognize call when the tenant's recognize audio of the UTC day reached
    ``recognize_seconds_per_day`` (``held``: the tenant's quotas as read with its key)."""
    limit_secs = quotas.limit(held, quotas.RECOGNIZE_SECONDS_PER_DAY, settings)
    if not limit_secs:
        return
    used = consumption.used_audio_ms(conn, tenant, "day", recognize=True)
    if used >= limit_secs * 1000:
        exceeded = Exceeded(quotas.RECOGNIZE_SECONDS_PER_DAY, limit_secs, round(used / 1000, 3), "seconds")
        raise quota_exceeded(conn, exceeded, "day")
