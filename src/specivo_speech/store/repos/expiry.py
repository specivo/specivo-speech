"""The housekeeper's expiry of job records. Added in 0.2.0.

A job's record expires ``retain_secs`` after it ended (``jobs.expires_at``, set by every
statement of ``jobs`` that ends a job). ``expired_jobs`` finds them across tenants
through ``ix_jobs_expires_at``; ``delete_expired_jobs`` deletes them for one tenant,
checking the expiry again, never a record whose transcript is still live (a transcript
kept longer keeps its job). Its events and transcript tombstones go with it (``ON DELETE
CASCADE``).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from sqlalchemy import Connection, delete, exists, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import jobs, transcripts
from specivo_speech.store.types import utcnow


@dataclass(frozen=True, slots=True)
class GoneJob:
    """A deleted job record: its id and the webhook endpoint it named (its ``job.deleted``
    event goes there)."""

    id: uuid.UUID
    webhook_endpoint_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Due:
    tenant_id: uuid.UUID
    id: uuid.UUID


@cross_tenant
def expired_jobs(conn: Connection, limit: int, exclude: Collection[uuid.UUID] = ()) -> list[Due]:
    """Ended jobs of every tenant whose record has expired, the oldest first
    (``ix_jobs_expires_at``). A job whose transcript is still live is left out: it waits
    for the transcript, and must not hold the head of the queue meanwhile."""
    live_transcript = exists().where(
        transcripts.c.tenant_id == jobs.c.tenant_id,
        transcripts.c.job_id == jobs.c.id,
        transcripts.c.deleted_at.is_(None),
    )
    stmt = (
        select(jobs.c.tenant_id, jobs.c.id)
        .where(jobs.c.expires_at.is_not(None), jobs.c.expires_at <= utcnow(), ~live_transcript)
        .order_by(jobs.c.expires_at)
        .limit(limit)
    )
    if exclude:
        stmt = stmt.where(jobs.c.id.notin_(list(exclude)))
    return all_rows(conn, stmt, Due)


@tenant_scoped
def delete_expired_jobs(conn: Connection, tenant: TenantContext, job_ids: Sequence[uuid.UUID]) -> list[GoneJob]:
    """Delete those of these jobs whose record has expired and that have no live
    transcript (a transcript kept longer keeps its job); their events and transcript
    tombstones go with them. Returns the jobs deleted (with their webhook endpoint)."""
    if not job_ids:
        return []
    ids = list(job_ids)
    kept = select(transcripts.c.job_id).where(
        transcripts.c.tenant_id == tenant.tenant_id,
        transcripts.c.job_id.in_(ids),
        transcripts.c.deleted_at.is_(None),
    )
    # An ended job gets no new transcript (it is stored as the job ends), so the check
    # holds until the delete.
    with_transcript = set(conn.execute(kept).scalars())
    free = [i for i in ids if i not in with_transcript]
    if not free:
        return []
    stmt = (
        delete(jobs)
        .where(
            jobs.c.tenant_id == tenant.tenant_id,
            jobs.c.id.in_(free),
            jobs.c.expires_at <= utcnow(),
            jobs.c.status.notin_(("queued", "running")),
        )
        .returning(jobs.c.id, jobs.c.webhook_endpoint_id)
    )
    return [GoneJob(r.id, r.webhook_endpoint_id) for r in conn.execute(stmt)]
