"""Jobs: the queue.

A job is ``queued`` until a worker of its ``pool`` claims it (``running``, with
``claimed_by`` and a lease), then ends ``succeeded``, ``failed`` or ``cancelled``. Ways
back to ``queued``:

- a transient failure: ``attempts + 1``, ``run_after`` set to a backoff;
- a hand-back (the worker is stopping): ``handbacks + 1``, nothing else spent;
- an expired lease (the worker died): ``lease_losses + 1``; at the poison limit the
  job fails instead.

Every update by a worker is conditional on ``claimed_by``: a worker that lost its job
(its lease ran out and the sweep handed the job on) changes nothing. Whatever makes a
job claimable now also wakes the pool's workers (``store.notify``), in the same
transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, exists, func, insert, select, update
from sqlalchemy import delete as sql_delete

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.notify import wake
from specivo_speech.store.repos._rows import all_rows, changed, one, one_or_none
from specivo_speech.store.rows import JobRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import jobs, tenants
from specivo_speech.store.types import utc_after, utcnow

_COLUMNS = tuple(jobs.c[f] for f in JobRow.__dataclass_fields__)


@dataclass(frozen=True)
class NewJob:
    id: uuid.UUID
    request: dict[str, Any]
    input_file_id: uuid.UUID | None = None
    key_id: uuid.UUID | None = None
    type: str = "transcription"
    pool: str = "inference"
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
    backoff: Callable[[int], float]


@dataclass(frozen=True)
class FailureOutcome:
    status: str  # "queued" (retried later) or "failed"
    attempts: int
    delay_secs: float | None


@dataclass(frozen=True)
class ExpiredLease:
    id: uuid.UUID
    tenant_id: uuid.UUID


@dataclass(frozen=True)
class LeaseOutcome:
    status: str  # "queued" (claimable again) or "failed" (poison limit)
    lease_losses: int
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
    job = one(conn, stmt, JobRow)
    wake(conn, job.pool)
    return job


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
    """Put a ``failed`` job back in the queue with fresh attempts and lease losses; None
    when not failed."""
    stmt = (
        update(jobs)
        .where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id, jobs.c.status == "failed")
        .values(
            status="queued",
            stage=None,
            attempts=0,
            lease_losses=0,
            error=None,
            result=None,
            run_after=utcnow(),
            started_at=None,
            finished_at=None,
            updated_at=utcnow(),
        )
        .returning(*_COLUMNS)
    )
    job = one_or_none(conn, stmt, JobRow)
    if job is not None:
        wake(conn, job.pool)
    return job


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
        select(jobs.c.attempts, jobs.c.max_attempts, jobs.c.pool)
        .where(*_mine(tenant, job_id, worker_id))
        .with_for_update()
    ).first()
    if current is None:
        return None
    previous, max_attempts, pool = current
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
    if outcome.delay_secs == 0:
        wake(conn, pool)
    return outcome


@tenant_scoped
def hand_back(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID) -> bool:
    """The worker is stopping: the job goes back to ``queued``, free for any worker at
    once. Counts a hand-back; ``attempts`` and ``run_after`` stay as they are. False
    when the job is no longer ours."""
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(status="queued", stage=None, handbacks=jobs.c.handbacks + 1, updated_at=utcnow(), **_RELEASED)
        .returning(jobs.c.pool)
    )
    pool = conn.execute(stmt).scalar_one_or_none()
    if pool is None:
        return False
    wake(conn, pool)
    return True


@tenant_scoped
def recover_lease(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, max_lease_losses: int, error: dict[str, Any]
) -> LeaseOutcome | None:
    """A running job whose lease ran out (its worker died): back to ``queued`` with one
    more lease loss, or ``failed`` with ``error`` once it reaches ``max_lease_losses``.
    ``attempts`` stays. None when the lease is not expired (any more)."""
    expired = (
        jobs.c.tenant_id == tenant.tenant_id,
        jobs.c.id == job_id,
        jobs.c.status == "running",
        jobs.c.lease_expires_at < utcnow(),
    )
    current = conn.execute(
        select(jobs.c.lease_losses, jobs.c.attempts, jobs.c.pool).where(*expired).with_for_update()
    ).first()
    if current is None:
        return None
    losses, attempts, pool = current[0] + 1, current[1], current[2]
    if losses >= max_lease_losses:
        values: dict[str, Any] = {"status": "failed", "finished_at": utcnow(), "error": error}
        outcome = LeaseOutcome("failed", losses, attempts)
    else:
        values = {"status": "queued"}
        outcome = LeaseOutcome("queued", losses, attempts)
    stmt = (
        update(jobs).where(*expired).values(lease_losses=losses, stage=None, updated_at=utcnow(), **_RELEASED, **values)
    )
    conn.execute(stmt)
    if outcome.status == "queued":
        wake(conn, pool)
    return outcome


@cross_tenant
def claim_next(conn: Connection, *, pools: Sequence[str], worker_id: uuid.UUID, lease_secs: float) -> JobRow | None:
    """Take the best queued job of ``pools`` whose time has come, in one statement.

    Order: priority (high first), then age (UUID v7 id). ``SKIP LOCKED``: concurrent
    workers never wait for or take the same row. Only jobs of ``active`` tenants: a
    suspended tenant's jobs stay queued and run once the tenant is active again.
    """
    tenant_active = exists().where(tenants.c.id == jobs.c.tenant_id, tenants.c.status == "active")
    candidate = (
        select(jobs.c.id)
        .where(jobs.c.status == "queued", jobs.c.pool.in_(pools), jobs.c.run_after <= utcnow(), tenant_active)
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
def expired_leases(conn: Connection, limit: int = 100) -> list[ExpiredLease]:
    """Running jobs of every tenant whose lease ran out (read through ``ix_jobs_running``).

    The sweep then recovers each one for its tenant with ``recover_lease``, which checks
    the lease again under a row lock: a job whose worker extended the lease meanwhile is
    left alone.
    """
    stmt = (
        select(jobs.c.id, jobs.c.tenant_id)
        .where(jobs.c.status == "running", jobs.c.lease_expires_at < utcnow())
        .order_by(jobs.c.lease_expires_at)
        .limit(limit)
    )
    return all_rows(conn, stmt, ExpiredLease)


@cross_tenant
def count_by_status(conn: Connection) -> dict[str, int]:
    """Jobs of all tenants by status (admin status)."""
    rows = conn.execute(select(jobs.c.status, func.count()).group_by(jobs.c.status)).all()
    return {status: count for status, count in rows}
