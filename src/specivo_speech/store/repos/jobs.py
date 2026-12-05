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

A job's record expires ``retain_secs`` after it ended (added in 0.2.0): every statement
that ends a job sets ``expires_at`` with ``finished_at`` (``_ended``), a retry clears it.
The housekeeper deletes expired records (``store.repos.expiry``), never one whose
transcript is still live.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import Connection, Select, case, func, insert, literal_column, select, union_all, update
from sqlalchemy import delete as sql_delete

from specivo_speech.core import pools
from specivo_speech.core.pools import MEDIA as MEDIA_POOL
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.notify import wake
from specivo_speech.store.repos._rows import RowLock, all_rows, changed, identity, locked, one, one_or_none
from specivo_speech.store.rows import JobRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import files, jobs, tenants
from specivo_speech.store.types import utc_after, utcnow

_COLUMNS = tuple(jobs.c[f] for f in JobRow.__dataclass_fields__)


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
_ACTIVE = literal_column("'active'")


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
        )
        .returning(*_COLUMNS)
    )
    job = one(conn, stmt, JobRow)
    wake(conn, job.pool)
    return job


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, lock: RowLock = None) -> JobRow | None:
    stmt = locked(select(*_COLUMNS).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id), lock)
    return one_or_none(conn, stmt, JobRow)


@tenant_scoped
def get_many(conn: Connection, tenant: TenantContext, job_ids: Sequence[uuid.UUID]) -> list[JobRow]:
    """These jobs, newest first."""
    if not job_ids:
        return []
    stmt = (
        select(*_COLUMNS)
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
    job = one(conn, update(jobs).where(*mine).values(updated_at=utcnow(), **values).returning(*_COLUMNS), JobRow)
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
    stmt = select(*_COLUMNS).where(jobs.c.tenant_id == tenant.tenant_id).order_by(jobs.c.id.desc()).limit(limit)
    return all_rows(conn, stmt, JobRow)


@tenant_scoped
def delete(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> bool:
    """Delete a finished job (not queued or running); its events and transcript rows go
    with it (cascade). False when it is unknown or still open."""
    stmt = sql_delete(jobs).where(
        jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id, jobs.c.status.notin_(("queued", "running"))
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def retry(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> JobRow | None:
    """Put a ``failed`` job back in the queue with fresh attempts, lease losses and
    hand-overs; None when not failed. Its stage records and progress are cleared: a
    retried job starts from its first stage (checkpoints end with the job)."""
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
            started_at=None,
            finished_at=None,
            expires_at=None,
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


def _claimable(pool: str) -> Select:
    """The claimable jobs of one pool, best first: the order of ``ix_jobs_claim``.

    Priority (high first), then the time the job became claimable (``run_after``: its
    submission, or the end of a retry's backoff), then age (UUID v7 id). With one pool
    as an equality, PostgreSQL reads the index in this order and stops at the first row
    that passes (``Limit -> LockRows -> Index Scan``), however many jobs wait. The
    tenant check is a correlated subquery (a per-row filter), not a join, so the index
    order survives: a suspended tenant's jobs stay queued and run once it is active.
    """
    tenant_status = select(tenants.c.status).where(tenants.c.id == jobs.c.tenant_id).scalar_subquery()
    return (
        select(jobs.c.id, jobs.c.priority, jobs.c.run_after)
        .where(jobs.c.status == _QUEUED, jobs.c.pool == pool, jobs.c.run_after <= utcnow(), tenant_status == _ACTIVE)
        .order_by(jobs.c.priority.desc(), jobs.c.run_after, jobs.c.id)
        .limit(1)
    )


def _claim_in_pool(
    conn: Connection, pool: str, worker_id: uuid.UUID, lease_secs: float, job_id: uuid.UUID | None = None
) -> JobRow | None:
    """Claim the pool's best claimable job, or ``job_id`` when it is still claimable."""
    candidate = _claimable(pool).with_only_columns(jobs.c.id)
    if job_id is not None:
        candidate = candidate.where(jobs.c.id == job_id)
    candidate = candidate.with_for_update(skip_locked=True, of=jobs)
    stmt = (
        update(jobs)
        .where(jobs.c.id == candidate.scalar_subquery(), jobs.c.status == _QUEUED)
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


@dataclass(frozen=True)
class Affinity:
    """What makes a job cheaper for this worker: the models it holds loaded.

    Within the priority of the pool's best job, the claim takes the job whose plan uses
    the most of ``held`` (its recogniser counts double, each aligner once), the earliest
    of equals, among the ``window`` best claimable jobs. It never reorders priorities,
    and it never passes over a job claimable for ``max_skip_secs`` or longer: when the
    pool's best job has waited that long, it is taken as without affinity, so no job
    waits more than ``max_skip_secs`` beyond its turn for affinity's sake."""

    held: frozenset[str]
    max_skip_secs: float
    window: int = 32

    def score(self, recognizer: str | None, aligners: Any) -> int:
        found = 2 if recognizer in self.held else 0
        if isinstance(aligners, dict):
            found += sum(1 for model_id in set(aligners.values()) if model_id in self.held)
        return found


def _affine_choice(conn: Connection, pool: str, affinity: Affinity) -> uuid.UUID | None:
    """The job affinity prefers over the pool's best one, or None (take the best)."""
    recognizer = jobs.c.primary_model_id  # the plan's recogniser
    aligners = jobs.c.plan[("stages", "alignment", "models")]
    overdue = jobs.c.run_after <= utc_after(-affinity.max_skip_secs)
    stmt = (
        _claimable(pool)
        .with_only_columns(
            jobs.c.id, jobs.c.priority, recognizer.label("recognizer"), aligners.label("aligners"), overdue.label("due")
        )
        .limit(affinity.window)
    )
    rows = conn.execute(stmt).all()
    if not rows or rows[0].due:
        return None
    head = rows[0]
    best, best_score = None, affinity.score(head.recognizer, head.aligners)
    for row in rows[1:]:
        if row.priority != head.priority:
            break
        score = affinity.score(row.recognizer, row.aligners)
        if score > best_score:
            best, best_score = row.id, score
    return best


@cross_tenant
def claim_next(
    conn: Connection,
    *,
    pools: Sequence[str],
    worker_id: uuid.UUID,
    lease_secs: float,
    affinity: Affinity | None = None,
) -> JobRow | None:
    """Take the best claimable job of ``pools`` (see ``_claimable``) in one statement.

    ``SKIP LOCKED``: concurrent workers never wait for or take the same row. With
    several pools, each pool's best job is looked at first (one index-ordered read per
    pool, no lock); the pools are then tried best head first, each with its own claim
    statement, so priority still decides across pools. With ``affinity`` (an inference
    worker holding models), a pool other than ``media`` is read once more for a job of
    the same priority that uses those models (``Affinity``); when another worker took it
    meanwhile, the pool's best job is claimed instead.
    """
    order = _pools_best_head_first(conn, pools)
    if affinity is not None and (not affinity.held or affinity.max_skip_secs <= 0):
        affinity = None
    for pool in order:
        job = _claim_affine(conn, pool, worker_id, lease_secs, affinity) if pool != MEDIA_POOL else None
        job = job or _claim_in_pool(conn, pool, worker_id, lease_secs)
        if job is not None:
            return job
    return None


def _pools_best_head_first(conn: Connection, pools: Sequence[str]) -> list[str]:
    order = list(pools)
    if len(order) > 1:
        heads = []
        for pool in order:
            head = conn.execute(_claimable(pool)).first()
            if head is not None:
                heads.append((-head.priority, head.run_after, head.id, pool))
        order = [pool for *_, pool in sorted(heads)]
    return order


def _claim_affine(
    conn: Connection, pool: str, worker_id: uuid.UUID, lease_secs: float, affinity: Affinity | None
) -> JobRow | None:
    """The job affinity prefers, claimed; None when there is none or it was taken."""
    chosen = _affine_choice(conn, pool, affinity) if affinity is not None else None
    return _claim_in_pool(conn, pool, worker_id, lease_secs, chosen) if chosen is not None else None


@cross_tenant
def expired_leases(conn: Connection, limit: int = 100) -> list[ExpiredLease]:
    """Running jobs of every tenant whose lease ran out (read through ``ix_jobs_running``).

    The sweep then recovers each one for its tenant with ``recover_lease``, which checks
    the lease again under a row lock: a job whose worker extended the lease meanwhile is
    left alone.
    """
    stmt = (
        select(jobs.c.id, jobs.c.tenant_id)
        .where(jobs.c.status == _RUNNING, jobs.c.lease_expires_at < utcnow())
        .order_by(jobs.c.lease_expires_at)
        .limit(limit)
    )
    return all_rows(conn, stmt, ExpiredLease)


@dataclass(frozen=True)
class PoolLoad:
    """One pool's open jobs over every tenant (the operator's status)."""

    queued: int = 0
    running: int = 0
    expired_leases: int = 0  # running, lease run out, not yet recovered by the sweep


@cross_tenant
def load_by_pool(conn: Connection) -> dict[str, PoolLoad]:
    """Queued and running jobs of every tenant by pool. Reads only open jobs, through
    ``ix_jobs_claim`` (queued) and ``ix_jobs_running`` (running), never finished ones."""
    # One statement, so one snapshot: a job claimed meanwhile is never counted twice or
    # not at all. Each branch keeps its own partial index.
    expired = func.count().filter(jobs.c.lease_expires_at < utcnow())
    queued = select(_QUEUED.label("status"), jobs.c.pool, func.count(), literal_column("0"))
    running = select(_RUNNING.label("status"), jobs.c.pool, func.count(), expired)
    stmt = union_all(
        queued.where(jobs.c.status == _QUEUED).group_by(jobs.c.pool),
        running.where(jobs.c.status == _RUNNING).group_by(jobs.c.pool),
    )
    load: dict[str, PoolLoad] = {}
    for status, pool, count, lost in conn.execute(stmt):
        now = load.get(pool, PoolLoad())
        if status == "queued":
            load[pool] = replace(now, queued=count)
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
