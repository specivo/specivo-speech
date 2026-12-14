"""Admission control and quotas: whether a new job, an upload or a recognize call may start.

Checked in the transaction that inserts the job (or the file), with the tenant's row
locked (``lock_tenant``, taken before any file or job lock: tenant, then file, then job),
so one tenant's submissions are counted one after the other and its own limits are never
passed by requests at the same moment. Each limit is the tenant's own quota or the
deployment's default (``core.quotas``); 0 is no limit.

- ``max_queued_jobs`` and ``max_queued_audio_hours`` (the tenant's queued jobs): 429
  ``queue_full``.
- ``POOL_MAX_QUEUED_HOURS`` (every tenant's queued audio in a pool the job enters): 429
  ``queue_full``, but only for a tenant that has its **fair share** of it queued already,
  the ceiling divided by the tenants with jobs waiting there (the asking one included).
  So one tenant alone may use the whole ceiling, and never keeps another out: a tenant
  below its share, or with nothing queued, is let in above the ceiling. What waits can
  therefore pass the ceiling, at most by the newcomers' shares and one long job each;
  those over their share then wait until it has drained. Soft: tenants submitting at the same moment
  do not see each other's jobs.
- ``audio_hours_per_day`` and ``audio_hours_per_month`` (batch audio: usage records since
  the UTC day or month began, plus every queued or running job): 429 ``quota_exceeded``.
- A job whose audio alone is more than one of these audio limits: 413 ``too_large`` with
  ``details.quota`` (not retryable: waiting never helps).
- ``recognize_seconds_per_day`` (``POST /v1/recognize``, usage since the UTC day began plus
  the calls in flight, in every realtime process: ``realtime.quota``): 429
  ``quota_exceeded``.
- ``storage_gb`` (the tenant's uploads and conversion and edit outputs, not the internal
  recognition copies, plus what its open conversions and edits are expected to write, plus
  the upload or the new job's outputs): 413 ``too_large`` with ``details.quota``. The
  expected size is ``core.output_sizes`` (``services.reservations``), stored as
  ``jobs.reserved_bytes``, and estimated again by the media worker once its probe knows the
  input (``workers.output_room``). Retryable when only other jobs' reservations are in the way.

A tenant suspended (or being purged) since the key was checked is refused like its key: 401.

A job's audio is known at submit only when its input was probed; otherwise it counts with
the length that the header of a WAV, AIFF or FLAC file gives (``services.reservations``), or as
the input's size at ``ADMISSION_AUDIO_KBPS``, at most ``MEDIA_MAX_DURATION_SECS``. Both are a
client's word: before a transcription reaches a model, the media worker replaces them with the
real duration and checks the day's and the month's quota again (``workers.media_job``). 429s carry
``Retry-After``. For ``quota_exceeded`` it is the seconds until the next UTC day or month (for
a recognize call that only calls in flight keep out: its deadline).
For ``queue_full`` it is the time the tenant's own jobs need to drain enough of its queue at
the pace of the last hour (``consumption.recent_pace``; that of the pool for the pool's
ceiling), between ``MIN_RETRY_AFTER_SECS`` and ``MAX_RETRY_AFTER_SECS``;
``QUEUE_FULL_RETRY_AFTER_SECS`` when it finished fewer than two jobs in that hour. Other
tenants matter to it only through the size of the fair share.
``details`` names the quota, its limit and what the tenant used (``quota``, ``limit``,
``used``, ``unit``; no ``used`` for the pool ceiling, which counts other tenants' jobs). A
retried job is admitted again.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.security import unauthorized
from specivo_speech.core import output_sizes, quotas
from specivo_speech.core.conversions import KnownMedia
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import clock, consumption, tenants
from specivo_speech.store.repos.consumption import Period
from specivo_speech.store.rows import FileRow, TenantRow

# The pools a job enters. A function is asked only when the pool ceiling is checked: to know
# the inference pool of a transcription, it has to be planned.
type Route = Sequence[str] | Callable[[], Sequence[str]]

HOUR_MS = 3_600_000
GB = 1_000_000_000
MIN_RETRY_AFTER_SECS = 5
MAX_RETRY_AFTER_SECS = 900

_AUDIO_LIMITS = (quotas.MAX_QUEUED_AUDIO_HOURS, quotas.AUDIO_HOURS_PER_DAY, quotas.AUDIO_HOURS_PER_MONTH)
_PERIODS: tuple[tuple[str, Period], ...] = (
    (quotas.AUDIO_HOURS_PER_DAY, "day"),
    (quotas.AUDIO_HOURS_PER_MONTH, "month"),
)


@dataclass(frozen=True)
class Exceeded:
    """One limit a request would pass."""

    quota: str
    limit: float
    used: float | None  # None: not the tenant's own use (a pool every tenant shares)
    unit: str
    # How much of the tenant's queue must drain before the job fits (jobs, or milliseconds
    # of audio), at most all of it; None: not a queue limit.
    excess: int | None = None
    pool: str | None = None  # the one pool whose queue it is; None: the tenant's whole queue

    def details(self) -> dict[str, Any]:
        found = {"quota": self.quota, "limit": self.limit, "used": self.used, "unit": self.unit}
        return {k: v for k, v in found.items() if v is not None}


def _over(used_ms: int, audio_ms: int, limit_hours: float) -> bool:
    """A new job does not fit: it would pass the limit, or the limit is used up already
    (a job of unknown or tiny audio is not let in at the limit)."""
    limit_ms = limit_hours * HOUR_MS
    return used_ms + audio_ms > limit_ms or used_ms >= limit_ms


def _excess_ms(used_ms: int, audio_ms: int, limit_hours: float) -> int:
    return max(1, min(used_ms, math.ceil(used_ms + audio_ms - limit_hours * HOUR_MS)))


def _hours(ms: int) -> float:
    return round(ms / HOUR_MS, 3)


def _drain_secs(exceeded: Exceeded, pace: consumption.Pace | None) -> int | None:
    """The seconds until ``exceeded.excess`` has drained at ``pace``; None: cannot tell."""
    if pace is None or exceeded.excess is None:
        return None
    done = pace.jobs if exceeded.unit == "jobs" else pace.audio_ms
    if done <= 0:
        return None
    secs = math.ceil(max(1, exceeded.excess) * pace.secs / done)
    return min(MAX_RETRY_AFTER_SECS, max(MIN_RETRY_AFTER_SECS, secs))


def queue_full(conn: Connection, tenant: TenantContext, exceeded: Exceeded, settings: Settings) -> ApiError:
    pace = consumption.recent_pace(conn, tenant, exceeded.pool)
    wait = _drain_secs(exceeded, pace) or settings.queue_full_retry_after_secs
    message = f"The queue is full ({exceeded.quota}); retry later."
    return ApiError(
        429,
        ErrorCode.QUEUE_FULL,
        message,
        retryable=True,
        details=exceeded.details(),
        headers={"Retry-After": str(wait)},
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


def calls_in_flight(exceeded: Exceeded, wait_secs: int) -> ApiError:
    """The same quota, with room once the calls in flight have ended and were shorter than they
    reserved, or were not answered: worth another try after ``wait_secs``."""
    message = f"Calls in progress hold the rest of the quota {exceeded.quota}; retry when they have ended."
    return ApiError(
        429,
        ErrorCode.QUOTA_EXCEEDED,
        message,
        retryable=True,
        details=exceeded.details(),
        headers={"Retry-After": str(max(1, wait_secs))},
    )


# -- the audio of a new job ----------------------------------------------------------


def estimated_audio_ms(file: FileRow, settings: Settings) -> int | None:
    """The input's probed duration, or its size at ``ADMISSION_AUDIO_KBPS`` (a typical
    compressed rate, at most ``MEDIA_MAX_DURATION_SECS``) until the media worker's probe
    replaces it; None without either."""
    duration = KnownMedia.of_json(file.media).duration_ms
    if duration is not None:
        return duration
    if not file.bytes:
        return None
    secs = min(settings.media_max_duration_secs, file.bytes / (settings.admission_audio_kbps * 125))
    return int(secs * 1000)


def never_fits(exceeded: Exceeded) -> ApiError:
    """A job larger than the limit by itself: waiting never helps (not retryable)."""
    message = f"This job alone is more than the quota {exceeded.quota} allows."
    return ApiError(413, ErrorCode.TOO_LARGE, message, details=exceeded.details())


# -- jobs ------------------------------------------------------------------------------


def _queue_limits(
    conn: Connection, tenant: TenantContext, own: TenantRow | None, settings: Settings, audio_ms: int
) -> Exceeded | None:
    held = own.quotas if own else None
    found = consumption.open_jobs(conn, tenant)
    max_jobs = quotas.limit(held, quotas.MAX_QUEUED_JOBS, settings)
    if max_jobs and found.queued_jobs + 1 > max_jobs:
        excess = math.ceil(found.queued_jobs + 1 - max_jobs)
        return Exceeded(quotas.MAX_QUEUED_JOBS, max_jobs, found.queued_jobs, "jobs", excess)
    max_hours = quotas.limit(held, quotas.MAX_QUEUED_AUDIO_HOURS, settings)
    if max_hours and _over(found.queued_audio_ms, audio_ms, max_hours):
        used, excess = _hours(found.queued_audio_ms), _excess_ms(found.queued_audio_ms, audio_ms, max_hours)
        return Exceeded(quotas.MAX_QUEUED_AUDIO_HOURS, max_hours, used, "hours", excess)
    return None


def _alone(held: Any, settings: Settings, audio_ms: int) -> Exceeded | None:
    """The first audio limit this job passes by itself (with nothing else queued or used)."""
    limits = [(name, quotas.limit(held, name, settings)) for name in _AUDIO_LIMITS]
    limits.append(("pool_max_queued_hours", settings.pool_max_queued_hours))
    for name, hours in limits:
        if hours and audio_ms > hours * HOUR_MS:
            return Exceeded(name, hours, 0.0, "hours")
    return None


def _pool_ceiling(
    conn: Connection, tenant: TenantContext, settings: Settings, pools: Route, audio_ms: int
) -> Exceeded | None:
    """The ceiling of every tenant's queued audio, for a tenant at its fair share of it."""
    ceiling = settings.pool_max_queued_hours
    if not ceiling:
        return None
    for pool in pools if isinstance(pools, Sequence) else pools():
        queue = consumption.pool_queue(conn, pool, tenant.tenant_id)
        if not _over(queue.audio_ms, audio_ms, ceiling):
            continue
        share = ceiling / (queue.other_tenants + 1)
        if queue.own_jobs and _over(queue.own_audio_ms, audio_ms, share):
            excess = _excess_ms(queue.own_audio_ms, audio_ms, share)
            return Exceeded("pool_max_queued_hours", ceiling, None, "hours", excess, pool)  # others' stays private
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
        used = consumption.used_audio_ms(conn, tenant, period) + open_ms
        if _over(used, audio_ms, hours):
            return Exceeded(name, hours, _hours(used), "hours"), period
    return None


def lock_tenant(conn: Connection, tenant: TenantContext) -> TenantRow | None:
    """Lock the tenant's row (``FOR NO KEY UPDATE``) before any file or job of it is
    locked; ``admit`` and ``check_storage`` lock it again (a no-op in the transaction)."""
    return tenants.get_own(conn, tenant, lock=True)


def admit(
    conn: Connection, tenant: TenantContext, settings: Settings, *, pools: Route, audio_ms: int | None
) -> TenantRow:
    """Admit a new job of ``audio_ms`` (None: unknown, counts 0) that enters ``pools``,
    or raise its 429. Locks the tenant's row; returns it (its quotas, default language)."""
    own = tenants.get_own(conn, tenant, lock=True)
    if own is None or own.status != "active":
        raise unauthorized()
    audio = audio_ms or 0
    alone = _alone(own.quotas, settings, audio)
    if alone is not None:
        raise never_fits(alone)
    exceeded = _queue_limits(conn, tenant, own, settings, audio)
    exceeded = exceeded or _pool_ceiling(conn, tenant, settings, pools, audio)
    if exceeded is not None:
        raise queue_full(conn, tenant, exceeded, settings)
    over = _period_quotas(conn, tenant, own, settings, audio)
    if over is not None:
        raise quota_exceeded(conn, *over)
    return own


# -- storage -----------------------------------------------------------------------------

_STORAGE_FULL = "This would pass the tenant's storage quota; delete files first."
_STORAGE_RESERVED = (
    "The outputs expected of this tenant's open conversions and edits hold the rest of its storage quota; "
    "retry when those jobs have ended."
)


def _room(conn: Connection, tenant: TenantContext, settings: Settings) -> tuple[float, consumption.Storage] | None:
    """The tenant's storage quota in GB and what it uses, with its row locked; None: no quota."""
    own = tenants.get_own(conn, tenant, lock=True)
    limit_gb = quotas.limit(own.quotas if own else None, quotas.STORAGE_GB, settings)
    return (limit_gb, consumption.storage(conn, tenant)) if limit_gb else None


def check_storage(conn: Connection, tenant: TenantContext, settings: Settings, adding: int) -> None:
    """Refuse ``adding`` bytes that would take the tenant past ``storage_gb``: 413 ``too_large``
    with ``details.quota``, retryable when they would fit without what open jobs reserve."""
    room = _room(conn, tenant, settings)
    if room is None:
        return
    limit_gb, used = room
    if used.total + adding <= limit_gb * GB:
        return
    exceeded = Exceeded(quotas.STORAGE_GB, limit_gb, round(used.total / GB, 3), "gb")
    waits = used.stored + adding <= limit_gb * GB
    message = _STORAGE_RESERVED if waits else _STORAGE_FULL
    raise ApiError(413, ErrorCode.TOO_LARGE, message, retryable=waits, details=exceeded.details())


def reserve_output(conn: Connection, tenant: TenantContext, settings: Settings, estimate: output_sizes.Estimate) -> int:
    """``check_storage`` for a job whose outputs are expected to take ``estimate``; the bytes to
    store as its ``reserved_bytes`` in the same transaction.

    A guess refuses nothing that may fit: it takes at most the room there is, so a job of a
    file of unknown format gets in while there is any, and its worker decides once the probe
    knows the input. Otherwise such a file could be refused for good, since only a job probes it."""
    room = _room(conn, tenant, settings) if estimate.guess else None
    if room is not None and (free := int(room[0] * GB) - room[1].total) > 0:
        return min(estimate.bytes, free)
    check_storage(conn, tenant, settings, estimate.bytes)
    return estimate.bytes


# -- recognize ---------------------------------------------------------------------------


def recognize_over(held: Any, settings: Any, used_ms: int, audio_ms: int = 0) -> Exceeded | None:
    """``recognize_seconds_per_day`` when a call of ``audio_ms`` would pass it, or it is used
    up (``held``: the tenant's quotas as read with its key)."""
    limit_secs = quotas.limit(held, quotas.RECOGNIZE_SECONDS_PER_DAY, settings)
    if not limit_secs or (used_ms < limit_secs * 1000 and used_ms + audio_ms <= limit_secs * 1000):
        return None
    return Exceeded(quotas.RECOGNIZE_SECONDS_PER_DAY, limit_secs, round(used_ms / 1000, 3), "seconds")
