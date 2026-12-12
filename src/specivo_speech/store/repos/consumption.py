"""What a tenant uses now and used in a period: the numbers the quotas compare.

- **Open jobs:** queued jobs and their audio, read through ``ix_jobs_tenant_id_id_open``
  (a tenant's open jobs); queued audio of a whole pool through ``ix_jobs_claim``.
- **Usage in a period:** sums of ``usage_records`` since a UTC day or month started on
  the database's clock, read through ``ix_usage_records_tenant_id_at``.
- **Storage:** the bytes of the tenant's files that are not deleted (recognition copies
  excluded).

Audio of a job is ``jobs.audio_ms`` (an estimate until probed; null counts 0).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import ColumnElement, Connection, func, literal_column, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import files, jobs, usage_records
from specivo_speech.store.types import UTCDateTime, utcnow

_QUEUED = literal_column("'queued'")
_RUNNING = literal_column("'running'")

# The usage kind of POST /v1/recognize; every other kind is a batch job's.
RECOGNIZE_KIND = "recognize"
# ``usage.REMOTE_CALL``: a call to a remote engine, whose audio its job's record holds too.
REMOTE_CALL_KIND = "remote_call"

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


@cross_tenant
def pool_queued_audio_ms(conn: Connection, pool: str) -> int:
    """Queued audio of every tenant in one pool (the deployment's ceiling)."""
    stmt = select(func.coalesce(func.sum(func.coalesce(jobs.c.audio_ms, 0)), 0)).where(
        jobs.c.status == _QUEUED, jobs.c.pool == pool
    )
    return int(conn.execute(stmt).scalar_one())


def _period_start(period: Period) -> ColumnElement[datetime]:
    """The start of the current UTC day or month on the database's clock (SQL)."""
    return func.date_trunc(period, utcnow(), "UTC", type_=UTCDateTime())


@tenant_scoped
def used_audio_ms(conn: Connection, tenant: TenantContext, period: Period, *, recognize: bool) -> int:
    """Audio the tenant's usage records hold since the period started: recognize calls,
    or (``recognize=False``) every batch job."""
    # A remote call's audio is in its job's own record too: never counted twice.
    kind = (
        usage_records.c.kind == RECOGNIZE_KIND
        if recognize
        else usage_records.c.kind.not_in((RECOGNIZE_KIND, REMOTE_CALL_KIND))
    )
    stmt = select(func.coalesce(func.sum(usage_records.c.audio_ms), 0)).where(
        usage_records.c.tenant_id == tenant.tenant_id,
        usage_records.c.at >= _period_start(period),
        kind,
    )
    return int(conn.execute(stmt).scalar_one())


@tenant_scoped
def storage_bytes(conn: Connection, tenant: TenantContext) -> int:
    """Bytes of the tenant's stored files: uploads and conversion and edit outputs. Not
    deleted ones, and not the recognition copies the service makes for itself."""
    stmt = select(func.coalesce(func.sum(files.c.bytes), 0)).where(
        files.c.tenant_id == tenant.tenant_id, files.c.status != "deleted", files.c.role != "recognition"
    )
    return int(conn.execute(stmt).scalar_one())
