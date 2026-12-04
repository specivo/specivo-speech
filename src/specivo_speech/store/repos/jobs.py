"""Jobs: the queue.

A job is ``queued`` until a worker claims it (``running``, with ``claimed_by`` and a
lease), then ends ``succeeded``, ``failed`` or ``cancelled``; a failed attempt that may
be retried goes back to ``queued`` with ``run_after`` in the future. Every update by a
worker is conditional on ``claimed_by``: a worker that lost its job (its lease ran out
and the sweep handed the job on) changes nothing.

The queue rework replaces the lease rules (hand-back without spending an attempt, lease
losses, pools, per-tenant limits); the shape of these functions stays.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, case, exists, func, insert, select, update
from sqlalchemy import delete as sql_delete

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, changed, one, one_or_none
from specivo_speech.store.rows import JobRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import jobs, tenants
from specivo_speech.store.types import utc_after, utcnow

_COLUMNS = tuple(jobs.c[f] for f in JobRow.__dataclass_fields__)

# The error recorded on a job whose worker stopped (lease ran out).
INTERRUPTED_ERROR = {
    "code": "interrupted",
    "message": "the worker processing this job stopped",
    "retryable": True,
}


@dataclass(frozen=True)
class NewJob:
    id: uuid.UUID
    request: dict[str, Any]
    input_file_id: uuid.UUID | None = None
    key_id: uuid.UUID | None = None
    type: str = "transcription"
    pool: str = "default"
    priority: int = 5
    primary_model_id: str | None = None
    max_attempts: int = 3
    client_ref: str | None = None
    metadata: dict[str, Any] | None = field(default=None)


@dataclass(frozen=True)
class Failure:
    error: dict[str, Any]
    retryable: bool
    # Seconds before the next attempt, given the number of earlier failed attempts.
    backoff: Callable[[int], int]


@dataclass(frozen=True)
class FailureOutcome:
    status: str  # "queued" (retried later) or "failed"
    attempts: int
    delay_secs: int | None


@dataclass(frozen=True)
class RecoveredJob:
    id: uuid.UUID
    tenant_id: uuid.UUID
    status: str
    attempts: int


def _mine(tenant: TenantContext, job_id: uuid.UUID, worker_id: uuid.UUID) -> tuple[Any, ...]:
    return (
        jobs.c.tenant_id == tenant.tenant_id,
        jobs.c.id == job_id,
        jobs.c.status == "running",
        jobs.c.claimed_by == worker_id,
    )


_RELEASED = {"claimed_by": None, "lease_expires_at": None}


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewJob) -> JobRow:
    stmt = (
        insert(jobs)
        .values(
            id=new.id,
            tenant_id=tenant.tenant_id,
            key_id=new.key_id,
            type=new.type,
            pool=new.pool,
            priority=new.priority,
            request=new.request,
            primary_model_id=new.primary_model_id,
            input_file_id=new.input_file_id,
            max_attempts=new.max_attempts,
            client_ref=new.client_ref,
            metadata=new.metadata,
        )
        .returning(*_COLUMNS)
    )
    return one(conn, stmt, JobRow)


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> JobRow | None:
    stmt = select(*_COLUMNS).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id)
    return one_or_none(conn, stmt, JobRow)


@tenant_scoped
def list_recent(conn: Connection, tenant: TenantContext, limit: int = 50) -> list[JobRow]:
    """The tenant's jobs, newest first (UUID v7 ids sort by creation)."""
    stmt = select(*_COLUMNS).where(jobs.c.tenant_id == tenant.tenant_id).order_by(jobs.c.id.desc()).limit(limit)
    return all_rows(conn, stmt, JobRow)


@tenant_scoped
def delete(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> bool:
    """Delete the job; its events and transcript rows go with it (cascade)."""
    stmt = sql_delete(jobs).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id)
    return changed(conn.execute(stmt))


@tenant_scoped
def retry(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> JobRow | None:
    """Put a ``failed`` job back in the queue with fresh attempts; None when not failed."""
    stmt = (
        update(jobs)
        .where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id, jobs.c.status == "failed")
        .values(
            status="queued",
            stage=None,
            attempts=0,
            error=None,
            result=None,
            run_after=utcnow(),
            started_at=None,
            finished_at=None,
            updated_at=utcnow(),
        )
        .returning(*_COLUMNS)
    )
    return one_or_none(conn, stmt, JobRow)


@tenant_scoped
def set_stage(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, stage: str) -> bool:
    stmt = update(jobs).where(*_mine(tenant, job_id, worker_id)).values(stage=stage, updated_at=utcnow())
    return changed(conn.execute(stmt))


@tenant_scoped
def extend_lease(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, lease_secs: float
) -> bool:
    """The heartbeat: push the lease forward. False when the job is no longer ours."""
    stmt = update(jobs).where(*_mine(tenant, job_id, worker_id)).values(lease_expires_at=utc_after(lease_secs))
    return changed(conn.execute(stmt))


@tenant_scoped
def succeed(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, result: dict[str, Any]
) -> bool:
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(
            status="succeeded",
            stage=None,
            progress=1.0,
            result=result,
            error=None,
            finished_at=utcnow(),
            updated_at=utcnow(),
            **_RELEASED,
        )
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def record_failure(
    conn: Connection,
    tenant: TenantContext,
    job_id: uuid.UUID,
    *,
    worker_id: uuid.UUID,
    failure: Failure,
) -> FailureOutcome | None:
    """A failed attempt: back to ``queued`` after ``backoff(previous attempts)`` seconds,
    or ``failed`` for good (not retryable, or the last attempt). None when the job is no
    longer ours."""
    current = conn.execute(
        select(jobs.c.attempts, jobs.c.max_attempts).where(*_mine(tenant, job_id, worker_id)).with_for_update()
    ).first()
    if current is None:
        return None
    previous, max_attempts = current
    attempts = previous + 1
    if failure.retryable and attempts < max_attempts:
        delay = failure.backoff(previous)
        values: dict[str, Any] = {"status": "queued", "run_after": utc_after(delay), "finished_at": None}
        outcome = FailureOutcome("queued", attempts, delay)
    else:
        values = {"status": "failed", "finished_at": utcnow()}
        outcome = FailureOutcome("failed", attempts, None)
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(attempts=attempts, error=failure.error, stage=None, updated_at=utcnow(), **_RELEASED, **values)
    )
    conn.execute(stmt)
    return outcome


@cross_tenant
def claim_next(conn: Connection, *, pool: str, worker_id: uuid.UUID, lease_secs: float) -> JobRow | None:
    """Take the best queued job of ``pool`` whose time has come, in one statement.

    Order: priority (high first), then age (UUID v7 id). ``SKIP LOCKED``: concurrent
    workers never wait for or take the same row. Only jobs of ``active`` tenants: a
    suspended tenant's jobs stay queued and run once the tenant is active again.
    """
    tenant_active = exists().where(tenants.c.id == jobs.c.tenant_id, tenants.c.status == "active")
    candidate = (
        select(jobs.c.id)
        .where(jobs.c.status == "queued", jobs.c.pool == pool, jobs.c.run_after <= utcnow(), tenant_active)
        .order_by(jobs.c.priority.desc(), jobs.c.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    stmt = (
        update(jobs)
        .where(jobs.c.id == candidate)
        .values(
            status="running",
            claimed_by=worker_id,
            lease_expires_at=utc_after(lease_secs),
            started_at=utcnow(),
            updated_at=utcnow(),
        )
        .returning(*_COLUMNS)
    )
    return one_or_none(conn, stmt, JobRow)


@cross_tenant
def recover_expired(conn: Connection) -> list[RecoveredJob]:
    """Return running jobs whose lease ran out to the queue (or fail them on their last
    attempt). An interruption costs an attempt until the queue rework changes the lease rules."""
    expired = (
        select(jobs.c.id)
        .where(jobs.c.status == "running", jobs.c.lease_expires_at < utcnow())
        .with_for_update(skip_locked=True)
    )
    retry = jobs.c.attempts + 1 < jobs.c.max_attempts
    stmt = (
        update(jobs)
        .where(jobs.c.id.in_(expired))
        .values(
            status=case((retry, "queued"), else_="failed"),
            finished_at=case((retry, None), else_=utcnow()),
            run_after=utcnow(),
            attempts=jobs.c.attempts + 1,
            error=INTERRUPTED_ERROR,
            stage=None,
            updated_at=utcnow(),
            **_RELEASED,
        )
        .returning(jobs.c.id, jobs.c.tenant_id, jobs.c.status, jobs.c.attempts)
    )
    return all_rows(conn, stmt, RecoveredJob)


@cross_tenant
def count_by_status(conn: Connection) -> dict[str, int]:
    """Jobs of all tenants by status (admin status)."""
    rows = conn.execute(select(jobs.c.status, func.count()).group_by(jobs.c.status)).all()
    return {status: count for status, count in rows}
