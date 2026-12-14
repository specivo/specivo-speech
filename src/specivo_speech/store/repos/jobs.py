"""Jobs: the queue.

A job is ``queued`` until a worker of its ``pool`` claims it (``running``, with
``claimed_by`` and a lease), then ends ``succeeded``, ``failed`` or ``cancelled``. Ways
back to ``queued``:

- a transient failure: ``attempts + 1``, ``run_after`` set to a backoff;
- a hand-back (the worker is stopping): ``handbacks + 1``, nothing else spent;
- an expired lease (the worker died): ``lease_losses + 1``; at the poison limit the
  job fails instead;
- a hand-over: the worker finished a stage whose successor runs in another pool
  (``pool`` changes; nothing is counted).

A cancel of a ``queued`` job ends it at once. A ``running`` job gets
``cancel_requested``: its worker stops at the next safe point and ends it
``cancelled``, and every way back to ``queued`` above ends it ``cancelled`` instead. A
job already storing its result may still end ``succeeded`` with ``cancel_requested``.

Every update by a worker is conditional on ``claimed_by``: a worker that lost its job
(its lease ran out and the sweep handed the job on) changes nothing. Whatever makes a
job claimable now also wakes the pool's workers (``store.notify``), in the same
transaction.

The claim (which job a worker takes next) is ``store.repos.claiming``.

A job's record expires ``retain_secs`` after it ended (added in 0.2.0): every statement
that ends a job sets ``expires_at`` with ``finished_at`` (``_ended``), a retry clears it.
The housekeeper deletes expired records (``store.repos.expiry``), never one whose
transcript is still live.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, case, func, insert, literal_column, select, union_all, update
from sqlalchemy import delete as sql_delete

from specivo_speech.core import edits, pools, tracing
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.notify import wake
from specivo_speech.store.repos._rows import (
    RowLock,
    all_rows,
    changed,
    identity,
    locked,
    of_active_tenant,
    one,
    one_or_none,
)
from specivo_speech.store.rows import JobRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import files, jobs
from specivo_speech.store.types import UTCDateTime, utc_after, utcnow

COLUMNS = tuple(jobs.c[f] for f in JobRow.__dataclass_fields__)


@dataclass(frozen=True)
class NewJob:
    id: uuid.UUID
    request: dict[str, Any]
    input_file_id: uuid.UUID | None = None
    # The models of each stage, decided at submit (pipeline.planner.Plan.to_json()).
    plan: dict[str, Any] | None = None
    key_id: uuid.UUID | None = None
    type: str = "transcription"
    pool: str = pools.MEDIA
    priority: int = 5
    primary_model_id: str | None = None
    max_attempts: int = 3
    client_ref: str | None = None
    metadata: dict[str, Any] | None = field(default=None)
    # The record is kept this long after the job ends; None: until deleted.
    retain_secs: int | None = None
    # The job's audio (milliseconds) as known at submit: the probed duration, or the
    # input's size at ADMISSION_AUDIO_KBPS; None: unknown (the quotas count 0).
    audio_ms: int | None = None
    # The trace the job's spans continue: the creating request's
    # (``core.tracing.current_traceparent()``); None: a trace of its own. Without a default,
    # so that no caller forgets it.
    trace_parent: str | None = field(kw_only=True)
    # The webhook endpoint the job's events go to (the request's ``webhook_endpoint_id``).
    webhook_endpoint_id: uuid.UUID | None = None
    # What its outputs are expected to take in the blob store (core.output_sizes); None: none.
    reserved_bytes: int | None = None


@dataclass(frozen=True)
class StagesUpdate:
    """What the stage runner writes: every stage record, the stage running now (None
    between stages) and the overall progress."""

    stages: list[dict[str, Any]]
    stage: str | None
    progress: float | None


@dataclass(frozen=True)
class Failure:
    error: dict[str, Any]
    retryable: bool
    # Seconds before the next attempt, given the number of earlier failed attempts.
    backoff: Callable[[int], float]


@dataclass(frozen=True)
class FailureOutcome:
    status: str  # "queued" (retried later), "failed", or "cancelled" (a cancel was requested)
    attempts: int
    delay_secs: float | None


@dataclass(frozen=True)
class HandBack:
    status: str  # "queued", or "cancelled" when a cancel was requested
    pool: str


@dataclass(frozen=True)
class ScannedJob:
    """What a list scan reads of each job: enough to filter, not the whole row."""

    id: uuid.UUID
    type: str
    status: str


@dataclass(frozen=True)
class Beat:
    """A heartbeat's answer: still ours, and whether a cancel was requested."""

    ours: bool
    cancel_requested: bool = False

    def __bool__(self) -> bool:
        return self.ours


@dataclass(frozen=True)
class ExpiredLease:
    id: uuid.UUID
    tenant_id: uuid.UUID
    pool: str = pools.MEDIA
    type: str = "transcription"


@dataclass(frozen=True)
class LeaseOutcome:
    status: str  # "queued" (claimable again), "failed" (poison limit) or "cancelled" (requested)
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


def _ended() -> dict[str, Any]:
    """The job ends now: ``finished_at``, and ``expires_at`` of its record (null when it
    is kept until deleted)."""
    return {"finished_at": utcnow(), "expires_at": utc_after(jobs.c.retain_secs)}


# A way back to ``queued`` that ends the job instead when a cancel was requested.
_REQUEUE_OR_CANCEL = {
    "status": case((jobs.c.cancel_requested, "cancelled"), else_="queued"),
    "finished_at": case((jobs.c.cancel_requested, utcnow()), else_=None),
    "expires_at": case((jobs.c.cancel_requested, utc_after(jobs.c.retain_secs)), else_=None),
}

# Status values the partial indexes are defined on (ix_jobs_claim: queued,
# ix_jobs_running: running), rendered as literals in the statements that should use
# them: a bound parameter would not match the index predicate in a generic plan.
_QUEUED = literal_column("'queued'")
_RUNNING = literal_column("'running'")


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewJob) -> JobRow:
    stmt = (
        insert(jobs)
        .values(
            **identity(new.id),
            tenant_id=tenant.tenant_id,
            key_id=new.key_id,
            type=new.type,
            pool=new.pool,
            priority=new.priority,
            request=new.request,
            plan=new.plan,
            primary_model_id=new.primary_model_id,
            input_file_id=new.input_file_id,
            max_attempts=new.max_attempts,
            client_ref=new.client_ref,
            metadata=new.metadata,
            retain_secs=new.retain_secs,
            audio_ms=new.audio_ms,
            trace_parent=tracing.valid_traceparent(new.trace_parent),
            webhook_endpoint_id=new.webhook_endpoint_id,
            reserved_bytes=new.reserved_bytes,
        )
        .returning(*COLUMNS)
    )
    job = one(conn, stmt, JobRow)
    wake(conn, job.pool)
    return job


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, lock: RowLock = None) -> JobRow | None:
    stmt = locked(select(*COLUMNS).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id), lock)
    return one_or_none(conn, stmt, JobRow)


@tenant_scoped
def get_many(conn: Connection, tenant: TenantContext, job_ids: Sequence[uuid.UUID]) -> list[JobRow]:
    """These jobs, newest first."""
    if not job_ids:
        return []
    stmt = (
        select(*COLUMNS)
        .where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id.in_(list(job_ids)))
        .order_by(jobs.c.id.desc())
    )
    return all_rows(conn, stmt, JobRow)


@dataclass(frozen=True)
class ScanBounds:
    """The id range and the indexed filters of a list scan."""

    before: uuid.UUID | None = None  # exclusive upper bound (the cursor, or created_before)
    after: uuid.UUID | None = None  # exclusive lower bound (created_after)
    client_ref: str | None = None
    open_only: bool = False  # status queued or running: reads ix_jobs_tenant_id_id_open


@tenant_scoped
def scan(conn: Connection, tenant: TenantContext, bounds: ScanBounds, budget: int) -> list[ScannedJob]:
    """Up to ``budget`` jobs, newest first, inside ``bounds``; the caller filters the rest
    (so a filtered list reads a bounded number of rows per page)."""
    stmt = select(jobs.c.id, jobs.c.type, jobs.c.status).where(jobs.c.tenant_id == tenant.tenant_id)
    if bounds.before is not None:
        stmt = stmt.where(jobs.c.id < bounds.before)
    if bounds.after is not None:
        stmt = stmt.where(jobs.c.id > bounds.after)
    if bounds.client_ref is not None:
        stmt = stmt.where(jobs.c.client_ref == bounds.client_ref)
    if bounds.open_only:
        stmt = stmt.where(jobs.c.status.in_([_QUEUED, _RUNNING]))
    return all_rows(conn, stmt.order_by(jobs.c.id.desc()).limit(budget), ScannedJob)


@tenant_scoped
def reads_file(
    conn: Connection, tenant: TenantContext, file_id: uuid.UUID, except_job: uuid.UUID | None = None
) -> bool:
    """A queued or running job (other than ``except_job``) reads the file: its input is
    the file, a live recognition copy of the file, or, when the file is such a copy, the
    file it was made from (a job of the source reads the copy; a job of the copy keeps
    its source, which goes with the copy)."""
    mine = files.c.tenant_id == tenant.tenant_id
    recognition = files.c.role == "recognition"
    copies = select(files.c.id).where(
        mine, recognition, files.c.derived_from_id == file_id, files.c.status != "deleted"
    )
    parent = select(files.c.derived_from_id).where(mine, recognition, files.c.id == file_id)
    # The ids first, then one lookup: an IN list of values (``= ANY`` to PostgreSQL) is
    # an index condition on ix_jobs_tenant_id_input_file_id; an IN subquery was planned
    # as a scan of all the tenant's jobs, joined afterwards.
    ids = [file_id, *conn.execute(union_all(copies, parent)).scalars()]
    stmt = select(jobs.c.id).where(
        jobs.c.tenant_id == tenant.tenant_id,
        jobs.c.input_file_id.in_(ids),
        jobs.c.status.in_([_QUEUED, _RUNNING]),
    )
    if except_job is not None:
        stmt = stmt.where(jobs.c.id != except_job)
    return conn.execute(stmt.limit(1)).first() is not None


# The most media jobs of one input a time map's chain looks through (``producer``).
_MAX_PRODUCERS = 1000


@tenant_scoped
def producer(conn: Connection, tenant: TenantContext, output: uuid.UUID, input_file_id: uuid.UUID) -> JobRow | None:
    """The succeeded conversion or edit of ``input_file_id`` that wrote the file
    ``output`` (one of its ``result.output_file_ids``), or None. Added in 0.3.0 for a
    time map's chain. Reads the input's jobs through ix_jobs_tenant_id_input_file_id and
    picks in Python (no JSON operator: the store stays portable)."""
    stmt = (
        select(*COLUMNS)
        .where(
            jobs.c.tenant_id == tenant.tenant_id,
            jobs.c.input_file_id == input_file_id,
            jobs.c.type.in_(["conversion", "edit"]),
            jobs.c.status == "succeeded",
        )
        .order_by(jobs.c.id.desc())
        .limit(_MAX_PRODUCERS)
    )
    wanted = str(output)
    for job in all_rows(conn, stmt, JobRow):
        if wanted in ((job.result or {}).get("output_file_ids") or []):
            return job
    return None


@tenant_scoped
def timeline_files(
    conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID, job_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """The files whose playback the times of a transcript match, from the job that made it: every
    output of the edit that re-timed it (``source.timeline.file_id`` names the first), else the
    file the job transcribed. Empty when the job is gone. Added in 0.4.0."""
    job = get(conn, tenant, job_id)
    if job is None:
        return ()
    retimed = edits.retimed_files(job.result, transcript_id)
    return retimed or ((job.input_file_id,) if job.input_file_id else ())


@tenant_scoped
def cancel(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> tuple[str, JobRow] | None:
    """Cancel a job. Returns what happened and the job after it, or None when unknown:

    - ``cancelled``: it was queued and is cancelled now;
    - ``requested``: it is running; ``cancel_requested`` is set now;
    - ``requested_before``: it is running and was asked to stop before; nothing changed;
    - ``already``: it was cancelled before;
    - ``finished``: it succeeded or failed; nothing changed.
    """
    mine = (jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id)
    found = conn.execute(select(jobs.c.status, jobs.c.cancel_requested).where(*mine).with_for_update()).first()
    if found is None:
        return None
    status, requested = found
    if status == "running" and requested:
        job = get(conn, tenant, job_id)
        assert job is not None
        return "requested_before", job
    if status == "queued":
        values: dict[str, Any] = {"status": "cancelled", "stage": None, **_ended()}
        outcome = "cancelled"
    elif status == "running":
        values = {"cancel_requested": True}
        outcome = "requested"
    else:
        job = get(conn, tenant, job_id)
        assert job is not None
        return ("already" if status == "cancelled" else "finished"), job
    job = one(conn, update(jobs).where(*mine).values(updated_at=utcnow(), **values).returning(*COLUMNS), JobRow)
    return outcome, job


@tenant_scoped
def end_cancelled(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID) -> bool:
    """The worker stopped a job whose cancel was requested: ``cancelled``. False when not ours."""
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id), jobs.c.cancel_requested)
        .values(status="cancelled", stage=None, updated_at=utcnow(), **_ended(), **_RELEASED)
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def list_recent(conn: Connection, tenant: TenantContext, limit: int = 50) -> list[JobRow]:
    """The tenant's jobs, newest first (UUID v7 ids sort by creation)."""
    stmt = select(*COLUMNS).where(jobs.c.tenant_id == tenant.tenant_id).order_by(jobs.c.id.desc()).limit(limit)
    return all_rows(conn, stmt, JobRow)


@tenant_scoped
def webhook_endpoints_of(
    conn: Connection, tenant: TenantContext, job_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The webhook endpoint each of these jobs named (those that named none are left out)."""
    stmt = select(jobs.c.id, jobs.c.webhook_endpoint_id).where(
        jobs.c.tenant_id == tenant.tenant_id,
        jobs.c.id.in_(list(job_ids)),
        jobs.c.webhook_endpoint_id.is_not(None),
    )
    return {row.id: row.webhook_endpoint_id for row in conn.execute(stmt)}


@tenant_scoped
def delete(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> bool:
    """Delete a finished job (not queued or running); its events and transcript rows go
    with it (cascade). False when it is unknown or still open."""
    stmt = sql_delete(jobs).where(
        jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id, jobs.c.status.notin_(("queued", "running"))
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def retry(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, reserved_bytes: int | None = None
) -> JobRow | None:
    """Put a ``failed`` job back in the queue with fresh attempts, lease losses and
    hand-overs; None when not failed. Its stage records and progress are cleared: a
    retried job starts from its first stage (checkpoints end with the job).
    ``reserved_bytes``: what its outputs are expected to take now (None: none)."""
    stmt = (
        update(jobs)
        .where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id, jobs.c.status == "failed")
        .values(
            status="queued",
            stage=None,
            stages=None,
            progress=None,
            attempts=0,
            lease_losses=0,
            handovers=0,
            cancel_requested=False,
            error=None,
            result=None,
            run_after=utcnow(),
            reserved_bytes=reserved_bytes,
            started_at=None,
            finished_at=None,
            expires_at=None,
            updated_at=utcnow(),
        )
        .returning(*COLUMNS)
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
def set_stages(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, update_: StagesUpdate
) -> bool:
    """The job's stage records, the stage running now and the overall progress (the
    stage runner's journal). False when the job is no longer ours."""
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(stages=update_.stages, stage=update_.stage, progress=update_.progress, updated_at=utcnow())
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def set_progress(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, progress: float
) -> bool:
    """The overall progress, 0 to 1 (not indexed; written at most every few seconds)."""
    stmt = update(jobs).where(*_mine(tenant, job_id, worker_id)).values(progress=progress)
    return changed(conn.execute(stmt))


@tenant_scoped
def extend_lease(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, lease_secs: float
) -> Beat:
    """The heartbeat: push the lease forward, and learn whether a cancel was requested.
    ``ours`` is False when the job is no longer ours."""
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(lease_expires_at=utc_after(lease_secs))
        .returning(jobs.c.cancel_requested)
    )
    requested = conn.execute(stmt).scalar_one_or_none()
    return Beat(ours=requested is not None, cancel_requested=bool(requested))


@tenant_scoped
def set_warnings(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, warnings: list[dict[str, Any]]) -> None:
    """What did not run as asked (a preferred feature the model lacks); with the result."""
    stmt = update(jobs).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id).values(warnings=warnings)
    conn.execute(stmt)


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
            updated_at=utcnow(),
            **_ended(),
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
        select(jobs.c.attempts, jobs.c.max_attempts, jobs.c.pool, jobs.c.cancel_requested)
        .where(*_mine(tenant, job_id, worker_id))
        .with_for_update()
    ).first()
    if current is None:
        return None
    previous, max_attempts, pool, cancel_requested = current
    attempts = previous + 1
    values: dict[str, Any]
    if failure.retryable and attempts < max_attempts and cancel_requested:
        # It would go back to the queue, but its cancel was requested: it ends here.
        values = {"status": "cancelled", "error": None, **_ended()}
        outcome = FailureOutcome("cancelled", attempts, None)
    elif failure.retryable and attempts < max_attempts:
        delay = failure.backoff(previous)
        values = {"status": "queued", "run_after": utc_after(delay), "finished_at": None, "error": failure.error}
        values["expires_at"] = None
        outcome = FailureOutcome("queued", attempts, delay)
    else:
        values = {"status": "failed", "error": failure.error, **_ended()}
        outcome = FailureOutcome("failed", attempts, None)
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(attempts=attempts, stage=None, updated_at=utcnow(), **_RELEASED, **values)
    )
    conn.execute(stmt)
    if outcome.delay_secs == 0:
        wake(conn, pool)
    return outcome


@tenant_scoped
def hand_back(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID) -> HandBack | None:
    """The worker is stopping: the job goes back to ``queued``, free for any worker at
    once (``cancelled`` instead when a cancel was requested). Counts a hand-back;
    ``attempts`` and ``run_after`` stay as they are. None when the job is no longer ours."""
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(stage=None, handbacks=jobs.c.handbacks + 1, updated_at=utcnow(), **_RELEASED, **_REQUEUE_OR_CANCEL)
        .returning(jobs.c.status, jobs.c.pool)
    )
    row = conn.execute(stmt).first()
    if row is None:
        return None
    if row.status == "queued":
        wake(conn, row.pool)
    return HandBack(status=row.status, pool=row.pool)


@tenant_scoped
def hand_over(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, pool: str
) -> HandBack | None:
    """The worker finished its stage; the next one belongs to ``pool``: the job is
    ``queued`` there at once (``cancelled`` instead when a cancel was requested).
    Counts a hand-over, no attempt and no hand-back. None when the job is no longer ours.
    ``run_after`` becomes now: the job is claimable in the new pool from this moment, so
    it queues there in hand-over order and affinity's bound counts from here."""
    stmt = (
        update(jobs)
        .where(*_mine(tenant, job_id, worker_id))
        .values(
            pool=pool,
            stage=None,
            run_after=utcnow(),
            handovers=jobs.c.handovers + 1,
            updated_at=utcnow(),
            **_RELEASED,
            **_REQUEUE_OR_CANCEL,
        )
        .returning(jobs.c.status, jobs.c.pool)
    )
    row = conn.execute(stmt).first()
    if row is None:
        return None
    if row.status == "queued":
        wake(conn, row.pool)
    return HandBack(status=row.status, pool=row.pool)


@tenant_scoped
def set_audio_ms(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, audio_ms: int
) -> bool:
    """The job's audio length as probed (it replaces the estimate made at submit)."""
    stmt = update(jobs).where(*_mine(tenant, job_id, worker_id)).values(audio_ms=audio_ms)
    return changed(conn.execute(stmt))


@tenant_scoped
def set_reserved_bytes(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, worker_id: uuid.UUID, reserved_bytes: int
) -> bool:
    """What the job's outputs are expected to take, as its worker's probe tells (it replaces
    the estimate made at submit). False when the job is no longer ours."""
    stmt = update(jobs).where(*_mine(tenant, job_id, worker_id)).values(reserved_bytes=reserved_bytes)
    return changed(conn.execute(stmt))


@tenant_scoped
def recover_lease(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, *, max_lease_losses: int, error: dict[str, Any]
) -> LeaseOutcome | None:
    """A running job whose lease ran out (its worker died): back to ``queued`` with one
    more lease loss, or ``failed`` with ``error`` once it reaches ``max_lease_losses``.
    ``attempts`` stays. None when the lease is not expired (any more), or when another
    transaction holds the row (``SKIP LOCKED``: its owner or another sweep)."""
    expired = (
        jobs.c.tenant_id == tenant.tenant_id,
        jobs.c.id == job_id,
        jobs.c.status == "running",
        jobs.c.lease_expires_at < utcnow(),
    )
    current = conn.execute(
        select(jobs.c.lease_losses, jobs.c.attempts, jobs.c.pool, jobs.c.cancel_requested)
        .where(*expired)
        .with_for_update(skip_locked=True)
    ).first()
    if current is None:
        return None
    losses, attempts, pool = current[0] + 1, current[1], current[2]
    if current[3]:
        values: dict[str, Any] = {"status": "cancelled", **_ended()}
        outcome = LeaseOutcome("cancelled", losses, attempts)
    elif losses >= max_lease_losses:
        values = {"status": "failed", "error": error, **_ended()}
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
def end_all_leases(conn: Connection) -> int:
    """Let the lease of every running job run out now; how many. The sweep then recovers
    them (``recover_lease``). Only where no worker can be running (``queue.recovery.take_over``)."""
    stmt = update(jobs).where(jobs.c.status == _RUNNING).values(lease_expires_at=utc_after(-1))
    return conn.execute(stmt).rowcount


@cross_tenant
def expired_leases(conn: Connection, limit: int = 100) -> list[ExpiredLease]:
    """Running jobs of every tenant whose lease ran out (read through ``ix_jobs_running``).

    The sweep then recovers each one for its tenant with ``recover_lease``, which checks
    the lease again under a row lock: a job whose worker extended the lease meanwhile is
    left alone.
    """
    stmt = (
        select(jobs.c.id, jobs.c.tenant_id, jobs.c.pool, jobs.c.type)
        .where(jobs.c.status == _RUNNING, jobs.c.lease_expires_at < utcnow())
        .order_by(jobs.c.lease_expires_at)
        .limit(limit)
    )
    return all_rows(conn, stmt, ExpiredLease)


@dataclass(frozen=True)
class PoolLoad:
    """One pool's open jobs over every tenant (the operator's status, the queue gauges)."""

    queued: int = 0
    running: int = 0
    expired_leases: int = 0  # running, lease run out, not yet recovered by the sweep
    # The queued jobs' audio (probed, or estimated at submit; unknown counts 0).
    queued_audio_ms: int = 0
    # The earliest ``run_after`` of the claimable queued jobs (None: none is claimable now):
    # how long the pool's longest-waiting job has waited is the database's now minus it.
    oldest_claimable: datetime | None = None

    def oldest_wait_secs(self, now: datetime) -> float:
        """How long the longest-waiting claimable job has waited at ``now`` (the
        database's clock, ``clock.now``); 0 when none waits."""
        if self.oldest_claimable is None:
            return 0.0
        return max(0.0, round((now - self.oldest_claimable).total_seconds(), 3))


@cross_tenant
def load_by_pool(conn: Connection) -> dict[str, PoolLoad]:
    """Queued and running jobs of every tenant by pool. Reads only open jobs, through
    ``ix_jobs_claim`` (queued), ``ix_jobs_parked`` (the queued jobs of suspended tenants) and
    ``ix_jobs_running`` (running), never finished ones. A suspended tenant's job, parked or
    not, counts as queued and never as the longest-waiting one: nobody can claim it."""
    # One statement, so one snapshot: a job claimed meanwhile is never counted twice or
    # not at all. Each branch keeps its own partial index.
    expired = func.count().filter(jobs.c.lease_expires_at < utcnow())
    audio = func.coalesce(func.sum(jobs.c.audio_ms), 0)
    oldest = func.min(jobs.c.run_after).filter(jobs.c.run_after <= utcnow(), of_active_tenant())
    none = literal_column("NULL", UTCDateTime())
    queued = select(_QUEUED.label("status"), jobs.c.pool, func.count(), literal_column("0"), audio, oldest)
    running = select(_RUNNING.label("status"), jobs.c.pool, func.count(), expired, literal_column("0"), none)
    parked = select(_QUEUED.label("status"), jobs.c.pool, func.count(), literal_column("0"), audio, none)
    stmt = union_all(
        queued.where(jobs.c.status == _QUEUED, jobs.c.parked_at.is_(None)).group_by(jobs.c.pool),
        parked.where(jobs.c.status == _QUEUED, jobs.c.parked_at.is_not(None)).group_by(jobs.c.pool),
        running.where(jobs.c.status == _RUNNING).group_by(jobs.c.pool),
    )
    load: dict[str, PoolLoad] = {}
    for status, pool, count, lost, audio_ms, first in conn.execute(stmt):
        now = load.get(pool, PoolLoad())
        if status == "queued":
            load[pool] = replace(
                now,
                queued=now.queued + count,
                queued_audio_ms=now.queued_audio_ms + int(audio_ms),
                oldest_claimable=first or now.oldest_claimable,
            )
        else:
            load[pool] = replace(now, running=count, expired_leases=lost)
    return load


@tenant_scoped
def unfinished_ids(conn: Connection, tenant: TenantContext, job_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """Those of these jobs that are still queued or running (their work files are
    kept by the blob sweep)."""
    if not job_ids:
        return set()
    stmt = select(jobs.c.id).where(
        jobs.c.tenant_id == tenant.tenant_id,
        jobs.c.id.in_(list(job_ids)),
        jobs.c.status.in_(("queued", "running")),
    )
    return {uuid.UUID(str(job_id)) for job_id in conn.execute(stmt).scalars()}
