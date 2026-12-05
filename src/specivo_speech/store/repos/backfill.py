"""The retention backfill's reads and writes (``specivo-speech retention backfill``).
Added in 0.2.0.

Rows stored before 0.2.0 have no expiry. These functions find a tenant's rows without
one, a page at a time in id order, and give them the dates the backfill worked out
(``housekeeper.backfill``). Every write is conditional on the row still having no date
(and, for a job, still being in the state it was read in), so a row dated meanwhile, by
the service or another run, is never changed.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, func, select, update

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, changed
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import deletion_receipts, files, jobs, transcripts
from specivo_speech.store.types import utcnow

OPEN_STATUSES = ("queued", "running")
# The jobs that write files of the output roles.
_MAKERS = ("conversion", "edit")


def _page(stmt: Any, column: Any, after: uuid.UUID | None, limit: int) -> Any:
    if after is not None:
        stmt = stmt.where(column > after)
    return stmt.order_by(column).limit(limit)


# -- files ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UndatedFile:
    id: uuid.UUID
    created_at: datetime
    derived_from_id: uuid.UUID | None


@tenant_scoped
def undated_files(
    conn: Connection, tenant: TenantContext, roles: Sequence[str], after: uuid.UUID | None, limit: int
) -> list[UndatedFile]:
    """Live files of these roles stored before 0.2.0 (no expiry, and not marked kept
    by their period: ``files.KEPT``), in id order after ``after``."""
    stmt = select(files.c.id, files.c.created_at, files.c.derived_from_id).where(
        files.c.tenant_id == tenant.tenant_id,
        files.c.role.in_(list(roles)),
        files.c.status != "deleted",
        files.c.expires_at.is_(None),
        files.c.keep_after_use_secs.is_(None),
    )
    return all_rows(conn, _page(stmt, files.c.id, after, limit), UndatedFile)


@tenant_scoped
def output_makers(
    conn: Connection, tenant: TenantContext, source_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """The stored request of the conversion or edit job that wrote each output of these
    sources, by output file id (``result.output_file_ids``). An output whose job is gone
    is not in the answer."""
    if not source_ids:
        return {}
    stmt = select(jobs.c.request, jobs.c.result).where(
        jobs.c.tenant_id == tenant.tenant_id,
        jobs.c.input_file_id.in_(list(source_ids)),
        jobs.c.type.in_(_MAKERS),
        jobs.c.result.is_not(None),
    )
    found: dict[uuid.UUID, dict[str, Any]] = {}
    for request, result in conn.execute(stmt):
        for output in (result or {}).get("output_file_ids") or []:
            found[uuid.UUID(str(output))] = request or {}
    return found


@dataclass(frozen=True)
class FileDate:
    id: uuid.UUID
    # None with ``keep_after_use_secs = files.KEPT``: kept until deleted by its period.
    expires_at: datetime | None
    keep_after_use_secs: int | None


@tenant_scoped
def date_files(conn: Connection, tenant: TenantContext, dated: Sequence[FileDate]) -> int:
    """Give these live files their expiry (or mark them kept) where they still have
    neither; how many changed."""
    done = 0
    for row in dated:
        stmt = (
            update(files)
            .where(
                files.c.tenant_id == tenant.tenant_id,
                files.c.id == row.id,
                files.c.status != "deleted",
                files.c.expires_at.is_(None),
                files.c.keep_after_use_secs.is_(None),
            )
            .values(expires_at=row.expires_at, keep_after_use_secs=row.keep_after_use_secs, updated_at=utcnow())
        )
        done += changed(conn.execute(stmt))
    return done


# -- transcripts ---------------------------------------------------------------------


@dataclass(frozen=True)
class UndatedTranscript:
    id: uuid.UUID
    created_at: datetime
    # The job's stored request and record retention: the periods it goes by.
    request: dict[str, Any]
    retain_secs: int | None


@tenant_scoped
def undated_transcripts(
    conn: Connection, tenant: TenantContext, after: uuid.UUID | None, limit: int
) -> list[UndatedTranscript]:
    """Live transcripts without an expiry, with their job's request, in id order."""
    stmt = (
        select(transcripts.c.id, transcripts.c.created_at, jobs.c.request, jobs.c.retain_secs)
        .join(jobs, (jobs.c.tenant_id == transcripts.c.tenant_id) & (jobs.c.id == transcripts.c.job_id))
        .where(
            transcripts.c.tenant_id == tenant.tenant_id,
            jobs.c.tenant_id == tenant.tenant_id,
            transcripts.c.deleted_at.is_(None),
            transcripts.c.expires_at.is_(None),
        )
    )
    return all_rows(conn, _page(stmt, transcripts.c.id, after, limit), UndatedTranscript)


@tenant_scoped
def date_transcripts(conn: Connection, tenant: TenantContext, dated: Sequence[tuple[uuid.UUID, datetime]]) -> int:
    """Give these live transcripts their expiry where they still have none."""
    done = 0
    for transcript_id, expires_at in dated:
        stmt = (
            update(transcripts)
            .where(
                transcripts.c.tenant_id == tenant.tenant_id,
                transcripts.c.id == transcript_id,
                transcripts.c.deleted_at.is_(None),
                transcripts.c.expires_at.is_(None),
            )
            .values(expires_at=expires_at)
        )
        done += changed(conn.execute(stmt))
    return done


# -- jobs ----------------------------------------------------------------------------


@dataclass(frozen=True)
class UndatedJob:
    id: uuid.UUID
    status: str
    finished_at: datetime | None
    request: dict[str, Any]
    retain_secs: int | None


@tenant_scoped
def undated_jobs(conn: Connection, tenant: TenantContext, after: uuid.UUID | None, limit: int) -> list[UndatedJob]:
    """Ended jobs whose record has no expiry, and every queued or running job, in id
    order (the caller tells which open jobs stored their periods already)."""
    stmt = select(jobs.c.id, jobs.c.status, jobs.c.finished_at, jobs.c.request, jobs.c.retain_secs).where(
        jobs.c.tenant_id == tenant.tenant_id,
        (jobs.c.finished_at.is_not(None) & jobs.c.expires_at.is_(None)) | jobs.c.status.in_(OPEN_STATUSES),
    )
    return all_rows(conn, _page(stmt, jobs.c.id, after, limit), UndatedJob)


@dataclass(frozen=True)
class JobDate:
    id: uuid.UUID
    # The job's request with the periods it goes by (``request["expiry"]``), and the
    # seconds its record is kept after it ends.
    request: dict[str, Any]
    retain_secs: int | None
    # An ended job: when it ended (as read) and when its record expires (None: kept).
    finished_at: datetime | None = None
    expires_at: datetime | None = None


@tenant_scoped
def date_jobs(conn: Connection, tenant: TenantContext, dated: Sequence[JobDate]) -> int:
    """Store these jobs' periods. An ended job gets its record's expiry, unless it was
    dated or retried meanwhile; an open job its periods only (its record is dated when
    it ends, from ``retain_secs``), unless it ended or stored them meanwhile."""
    done = 0
    for row in dated:
        stmt = update(jobs).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == row.id)
        if row.finished_at is not None:
            stmt = stmt.where(jobs.c.finished_at == row.finished_at, jobs.c.expires_at.is_(None)).values(
                request=row.request, retain_secs=row.retain_secs, expires_at=row.expires_at, updated_at=utcnow()
            )
        else:
            stmt = stmt.where(jobs.c.status.in_(OPEN_STATUSES), jobs.c.retain_secs.is_(None)).values(
                request=row.request, retain_secs=row.retain_secs, updated_at=utcnow()
            )
        done += changed(conn.execute(stmt))
    return done


# -- receipts ------------------------------------------------------------------------


@tenant_scoped
def receipts_before(conn: Connection, tenant: TenantContext, before: uuid.UUID) -> int:
    """How many of the tenant's receipts were written before ``before`` (an id bound,
    as ``deletions.expire`` compares)."""
    stmt = select(func.count()).where(
        deletion_receipts.c.tenant_id == tenant.tenant_id, deletion_receipts.c.id < before
    )
    return int(conn.execute(stmt).scalar_one())
