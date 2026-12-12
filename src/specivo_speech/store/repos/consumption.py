"""What a tenant uses now and used in a period: the numbers the quotas compare.

- **Open jobs:** queued jobs and their audio, read through ``ix_jobs_tenant_id_id_open``
  (a tenant's open jobs); the queue of a whole pool through ``ix_jobs_claim``, without the jobs
  of a suspended tenant (parked ones are not in that index).
- **Usage in a period:** sums of ``usage_records`` since a UTC day or month started on
  the database's clock, read from ``ix_usage_records_tenant_id_at_kind_audio_ms`` alone.
- **Recognize audio of the day:** the usage records plus the calls in flight
  (``recognize_calls``).
- **Storage:** the bytes of the tenant's files that are not deleted (recognition copies
  excluded), plus what its open conversions and edits are expected to write
  (``jobs.reserved_bytes``). There is no counter to keep: a job reserves by being open.
- **Pace:** what the tenant finished in the last hour, for ``Retry-After``.

A sum over two tables is one statement, so one snapshot: a job that ends or a call that is
recorded meanwhile is seen before or after, never neither.

Audio of a job is ``jobs.audio_ms`` (an estimate until probed; null counts 0).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import ColumnElement, Connection, and_, func, literal_column, select

from specivo_speech.core import pools
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import of_active_tenant
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import files, jobs, recognize_calls, usage_records
from specivo_speech.store.types import utc_after, utc_trunc, utcnow

_QUEUED = literal_column("'queued'")
_RUNNING = literal_column("'running'")

# The usage kind of POST /v1/recognize; every other kind is a batch job's.
RECOGNIZE_KIND = "recognize"
# ``usage.REMOTE_CALL``: a call to a remote engine, whose audio its job's record holds too.
REMOTE_CALL_KIND = "remote_call"
# No batch job of its own: a remote call's audio would count twice.
_NOT_JOBS = (RECOGNIZE_KIND, REMOTE_CALL_KIND)
# The usage kinds (job types) whose work ends in the media pool. A transcription leaves it
# without a record, so it is no measure of that pool.
_MEDIA_KINDS = (pools.CONVERSION, pools.EDIT)

type Period = Literal["day", "month"]  # a UTC calendar day or month


@dataclass(frozen=True)
class OpenJobs:
    queued_jobs: int = 0
    queued_audio_ms: int = 0
    # Queued and running together: work admitted that has no usage record yet.
    open_audio_ms: int = 0


@tenant_scoped
def open_jobs(conn: Connection, tenant: TenantContext) -> OpenJobs:
    audio = func.coalesce(jobs.c.audio_ms, 0)
    queued = jobs.c.status == _QUEUED
    stmt = select(
        func.count().filter(queued),
        func.coalesce(func.sum(audio).filter(queued), 0),
        func.coalesce(func.sum(audio), 0),
    ).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.status.in_([_QUEUED, _RUNNING]))
    count, queued_ms, open_ms = conn.execute(stmt).one()
    return OpenJobs(int(count), int(queued_ms), int(open_ms))


@dataclass(frozen=True)
class PoolQueue:
    """The queued jobs of one pool, those of tenants that are not active left out: every
    tenant's, and one tenant's."""

    audio_ms: int = 0
    own_jobs: int = 0
    own_audio_ms: int = 0
    other_tenants: int = 0  # how many other tenants have jobs queued


@cross_tenant
def pool_queue(conn: Connection, pool: str, tenant_id: uuid.UUID) -> PoolQueue:
    """What waits in ``pool``, with the part of ``tenant_id``."""
    audio = func.coalesce(jobs.c.audio_ms, 0)
    own = jobs.c.tenant_id == tenant_id
    stmt = select(
        func.coalesce(func.sum(audio), 0),
        func.count().filter(own),
        func.coalesce(func.sum(audio).filter(own), 0),
        func.count(jobs.c.tenant_id.distinct()).filter(jobs.c.tenant_id != tenant_id),
    ).where(jobs.c.status == _QUEUED, jobs.c.parked_at.is_(None), jobs.c.pool == pool, of_active_tenant())
    return PoolQueue(*(int(value) for value in conn.execute(stmt).one()))


def _period_start(period: Period) -> ColumnElement[datetime]:
    """The start of the current UTC day or month on the database's clock (SQL)."""
    return utc_trunc(period, utcnow())


@tenant_scoped
def used_audio_ms(conn: Connection, tenant: TenantContext, period: Period) -> int:
    """Audio of the batch jobs the tenant's usage records hold since the period started."""
    stmt = select(func.coalesce(func.sum(usage_records.c.audio_ms), 0)).where(
        usage_records.c.tenant_id == tenant.tenant_id,
        usage_records.c.at >= _period_start(period),
        usage_records.c.kind.not_in(_NOT_JOBS),
    )
    return int(conn.execute(stmt).scalar_one())


@dataclass(frozen=True)
class Recognized:
    """A tenant's recognize audio of the UTC day (milliseconds)."""

    recorded: int  # in the usage records: there until the day ends
    in_flight: int  # of calls not answered yet: gone or recorded within their deadline

    @property
    def total(self) -> int:
        return self.recorded + self.in_flight


@tenant_scoped
def recognized_audio(conn: Connection, tenant: TenantContext) -> Recognized:
    """Recognize audio of the UTC day: the usage records and the calls in flight."""
    recorded = select(func.coalesce(func.sum(usage_records.c.audio_ms), 0)).where(
        usage_records.c.tenant_id == tenant.tenant_id,
        usage_records.c.at >= _period_start("day"),
        usage_records.c.kind == RECOGNIZE_KIND,
    )
    in_flight = select(func.coalesce(func.sum(recognize_calls.c.audio_ms), 0)).where(
        recognize_calls.c.tenant_id == tenant.tenant_id, recognize_calls.c.expires_at > utcnow()
    )
    found = conn.execute(select(recorded.scalar_subquery(), in_flight.scalar_subquery())).one()
    return Recognized(*(int(value) for value in found))


@dataclass(frozen=True)
class Pace:
    """What a tenant finished lately: ``jobs`` and their audio in ``secs``."""

    jobs: int
    audio_ms: int
    secs: float


# How far back the pace looks.
PACE_WINDOW_SECS = 3600


def _finished_in(pool: str | None) -> ColumnElement[bool]:
    """The usage records of batch jobs that ended in ``pool`` (None: in any). A record keeps no
    pool, so its job says which inference pool it was; one whose job is deleted counts in each."""
    kind = usage_records.c.kind
    if pool is None:
        return kind.not_in(_NOT_JOBS)
    if pool == pools.MEDIA:
        return kind.in_(_MEDIA_KINDS)
    return and_(kind == pools.TRANSCRIPTION, func.coalesce(jobs.c.pool, pool) == pool)


@tenant_scoped
def recent_pace(conn: Connection, tenant: TenantContext, pool: str | None = None) -> Pace | None:
    """The batch jobs the tenant finished in the last hour (``pool``: those that end in this
    pool) and the time they span, from the first of them until now; None with fewer than two
    (no interval to measure). The first one only starts the clock: its own work lies before it.

    The audio is the job's, as its queue counts it: a conversion's record holds that of every
    output (``split``: one per channel). The record's own when the job is deleted already."""
    t = usage_records.c
    audio = func.coalesce(func.sum(func.coalesce(jobs.c.audio_ms, t.audio_ms)), 0)
    same_job = and_(jobs.c.tenant_id == t.tenant_id, jobs.c.id == t.job_id)
    found = conn.execute(
        select(func.count(), audio, func.min(t.at), utcnow())
        .select_from(usage_records.outerjoin(jobs, same_job))
        .where(t.tenant_id == tenant.tenant_id, t.at >= utc_after(-PACE_WINDOW_SECS), _finished_in(pool))
    ).one()
    count, audio_ms, first, now = found
    if count < 2:
        return None
    secs = (now - first).total_seconds()
    return Pace(count - 1, int(audio_ms) * (count - 1) // count, secs) if secs > 0 else None


@dataclass(frozen=True)
class Storage:
    stored: int  # files: there until deleted
    reserved: int  # by open jobs: gone, or files, when they end

    @property
    def total(self) -> int:
        return self.stored + self.reserved


@tenant_scoped
def storage(conn: Connection, tenant: TenantContext) -> Storage:
    """Bytes the tenant's storage quota counts: its stored files (uploads and conversion and
    edit outputs; not deleted ones, and not the recognition copies the service makes for
    itself) plus what its queued and running jobs reserve. A job that succeeds stops being
    open in the transaction that adds its output's row, so the real size takes the
    reservation's place at once; one that fails, is cancelled or is deleted just stops."""
    stored = select(func.coalesce(func.sum(files.c.bytes), 0)).where(
        files.c.tenant_id == tenant.tenant_id, files.c.status != "deleted", files.c.role != "recognition"
    )
    reserved = select(func.coalesce(func.sum(jobs.c.reserved_bytes), 0)).where(
        jobs.c.tenant_id == tenant.tenant_id, jobs.c.status.in_([_QUEUED, _RUNNING])
    )
    found = conn.execute(select(stored.scalar_subquery(), reserved.scalar_subquery())).one()
    return Storage(*(int(value) for value in found))
