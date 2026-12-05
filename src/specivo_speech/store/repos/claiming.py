"""The claim: which queued job a worker takes next (the queue's order).

A job is claimable when it is ``queued`` in one of the worker's pools, its ``run_after``
has come, its tenant is active, and its tenant runs fewer jobs in that pool than its
running limit (``ClaimPolicy.max_running``, or the tenant's own ``max_running_jobs``
quota). The order is the job's **effective priority** (high first), then the time it
became claimable (``run_after``), then its age (UUID v7 id). The effective priority is
the job's priority plus one for every ``ClaimPolicy.aging_secs`` it has been claimable,
at most 9 (ageing: a low priority is delayed, never stuck behind a stream of higher ones).

Every read keeps the index-ordered plan of ``ix_jobs_claim`` (``Limit -> LockRows ->
Index Scan``): the tenant's status and running count are per-row filters (a correlated
``EXISTS``, the count through ``ix_jobs_running``), never a join or a sort. With ageing
the claim reads the head of each of the 10 priorities (one index probe each), picks the
best by effective priority, and claims it by id with ``SKIP LOCKED``; when another
worker took it meanwhile it tries again, then falls back to the strict order.

The running limit is soft: claims of the same tenant at the same moment each see the
count before the others and may pass it by the number of such claims.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Select, case, exists, func, literal_column, or_, select, union_all, update

from specivo_speech.core.pools import MEDIA as MEDIA_POOL
from specivo_speech.core.quotas import MAX_RUNNING_JOBS, PRIORITY_RANGE, TOP_PRIORITY
from specivo_speech.store.repos import clock
from specivo_speech.store.repos._rows import one_or_none
from specivo_speech.store.repos.jobs import COLUMNS
from specivo_speech.store.rows import JobRow
from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.tables import jobs, tenants
from specivo_speech.store.types import utc_after, utcnow

_QUEUED = literal_column("'queued'")
_RUNNING = literal_column("'running'")
_ACTIVE = literal_column("'active'")

# Rounds of "pick the best by effective priority, claim it by id" before the strict order.
_AGED_ATTEMPTS = 3


@dataclass(frozen=True)
class ClaimPolicy:
    """Ageing and the per-tenant running limit (``PRIORITY_AGING_MINUTES``,
    ``TENANT_MAX_RUNNING_JOBS``). 0 turns each off; a tenant's own ``max_running_jobs``
    quota applies whatever the default."""

    aging_secs: float = 0.0
    max_running: int = 0


def _running_limit_ok(pool: str, policy: ClaimPolicy) -> Any:
    """The job's tenant is active and runs fewer jobs in ``pool`` than its limit."""
    own = tenants.c.quotas[MAX_RUNNING_JOBS]
    limit = func.coalesce(case((func.jsonb_typeof(own) == "number", own.as_float()), else_=None), policy.max_running)
    running = jobs.alias("running")
    count = (
        select(func.count())
        .select_from(running)
        .where(running.c.tenant_id == jobs.c.tenant_id, running.c.status == _RUNNING, running.c.pool == pool)
        .correlate(jobs)
        .scalar_subquery()
    )
    return (
        exists()
        .where(tenants.c.id == jobs.c.tenant_id, tenants.c.status == _ACTIVE, or_(limit <= 0, count < limit))
        .correlate(jobs)
    )


def _claimable(pool: str, policy: ClaimPolicy) -> Select:
    """The claimable jobs of one pool in strict order (priority, ``run_after``, id): the
    order of ``ix_jobs_claim``. With one pool as an equality PostgreSQL reads the index in
    this order and stops at the first row that passes the filters, however many wait."""
    return (
        select(jobs.c.id, jobs.c.priority, jobs.c.run_after)
        .where(
            jobs.c.status == _QUEUED,
            jobs.c.pool == pool,
            jobs.c.run_after <= utcnow(),
            _running_limit_ok(pool, policy),
        )
        .order_by(jobs.c.priority.desc(), jobs.c.run_after, jobs.c.id)
        .limit(1)
    )


# -- ageing --------------------------------------------------------------------------


@dataclass(frozen=True)
class Head:
    """A pool's best claimable job by effective priority; ``strict``: it is also the best
    in strict order (no aged job outranks it), so affinity may choose within its priority."""

    id: uuid.UUID
    priority: int
    effective: int
    run_after: datetime
    strict: bool

    def key(self) -> tuple[int, datetime, uuid.UUID]:
        return (-self.effective, self.run_after, self.id)


def effective_priority(priority: int, run_after: datetime, now: datetime, aging_secs: float) -> int:
    """``priority`` plus one per ``aging_secs`` claimable, at most 9 (``now``: the
    database's clock)."""
    if aging_secs <= 0:
        return priority
    waited = max(0.0, (now - run_after).total_seconds())
    return min(TOP_PRIORITY, priority + int(waited // aging_secs))


def _level_heads(conn: Connection, pool: str, policy: ClaimPolicy) -> list[Any]:
    """The first claimable job of each priority (one index probe per priority)."""
    probes = [_claimable(pool, policy).where(jobs.c.priority == level).subquery() for level in PRIORITY_RANGE]
    return list(conn.execute(union_all(*(select(probe) for probe in probes))))


def best_head(conn: Connection, pool: str, policy: ClaimPolicy) -> Head | None:
    """The pool's best claimable job by effective priority (strict order without ageing)."""
    if policy.aging_secs <= 0:
        row = conn.execute(_claimable(pool, policy)).first()
        return None if row is None else Head(row.id, row.priority, row.priority, row.run_after, strict=True)
    rows = _level_heads(conn, pool, policy)
    if not rows:
        return None
    now = clock.now(conn)
    strict = max(rows, key=lambda r: r.priority)
    heads = [
        Head(r.id, r.priority, effective_priority(r.priority, r.run_after, now, policy.aging_secs), r.run_after, False)
        for r in rows
    ]
    best = min(heads, key=Head.key)
    return Head(best.id, best.priority, best.effective, best.run_after, strict=best.id == strict.id)


# -- affinity ------------------------------------------------------------------------


@dataclass(frozen=True)
class Affinity:
    """What makes a job cheaper for this worker: the models it holds loaded.

    Within the priority of the pool's best job, the claim takes the job whose plan uses
    the most of ``held`` (its recogniser counts double, each aligner once), the earliest
    of equals, among the ``window`` best claimable jobs. It never reorders priorities,
    and it never passes over a job claimable for ``max_skip_secs`` or longer: when the
    pool's best job has waited that long, it is taken as without affinity, so no job
    waits more than ``max_skip_secs`` beyond its turn for affinity's sake. Affinity
    applies only while no aged job outranks the pool's best in strict order."""

    held: frozenset[str]
    max_skip_secs: float
    window: int = 32

    def score(self, recognizer: str | None, aligners: Any) -> int:
        found = 2 if recognizer in self.held else 0
        if isinstance(aligners, dict):
            found += sum(1 for model_id in set(aligners.values()) if model_id in self.held)
        return found


def _affine_choice(conn: Connection, pool: str, affinity: Affinity, policy: ClaimPolicy) -> uuid.UUID | None:
    """The job affinity prefers over the pool's best one, or None (take the best)."""
    recognizer = jobs.c.primary_model_id  # the plan's recogniser
    aligners = jobs.c.plan[("stages", "alignment", "models")]
    overdue = jobs.c.run_after <= utc_after(-affinity.max_skip_secs)
    stmt = (
        _claimable(pool, policy)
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


# -- the claim -----------------------------------------------------------------------


@dataclass(frozen=True)
class Claimant:
    """Who claims: the worker, its lease, the models it holds (``affinity``) and the
    queue's policy (ageing, running limits)."""

    worker_id: uuid.UUID
    lease_secs: float
    affinity: Affinity | None = None
    policy: ClaimPolicy = ClaimPolicy()

    def take(self, conn: Connection, pool: str, job_id: uuid.UUID | None = None) -> JobRow | None:
        """Claim the pool's best claimable job in strict order, or ``job_id`` when it is
        still claimable."""
        candidate = _claimable(pool, self.policy).with_only_columns(jobs.c.id)
        if job_id is not None:
            candidate = candidate.where(jobs.c.id == job_id)
        candidate = candidate.with_for_update(skip_locked=True, of=jobs)
        stmt = (
            update(jobs)
            .where(jobs.c.id == candidate.scalar_subquery(), jobs.c.status == _QUEUED)
            .values(
                status="running",
                claimed_by=self.worker_id,
                lease_expires_at=utc_after(self.lease_secs),
                started_at=utcnow(),
                updated_at=utcnow(),
            )
            .returning(*COLUMNS)
        )
        return one_or_none(conn, stmt, JobRow)

    def strict(self, conn: Connection, pool: str) -> JobRow | None:
        """The pool's best job in strict order, or the one affinity prefers within its priority."""
        affinity = self.affinity
        if affinity is not None and affinity.held and affinity.max_skip_secs > 0 and pool != MEDIA_POOL:
            chosen = _affine_choice(conn, pool, affinity, self.policy)
            if chosen is not None:
                job = self.take(conn, pool, chosen)
                if job is not None:
                    return job
        return self.take(conn, pool)

    def aged(self, conn: Connection, pool: str, head: Head | None) -> JobRow | None:
        """The best job by effective priority, claimed by id; another round when it was
        taken meanwhile, then the strict order."""
        for _ in range(_AGED_ATTEMPTS):
            if head is None:
                return None
            if head.strict:
                return self.strict(conn, pool)
            job = self.take(conn, pool, head.id)
            if job is not None:
                return job
            head = best_head(conn, pool, self.policy)
        return self.strict(conn, pool)


@cross_tenant
def claim_next(conn: Connection, pools: Sequence[str], claimant: Claimant) -> JobRow | None:
    """Take the best claimable job of ``pools`` (see the module's docstring).

    ``SKIP LOCKED``: concurrent workers never wait for or take the same row. With several
    pools (or with ageing), each pool's best job is read first (no lock); the pools are
    then tried best head first, so the effective priority decides across pools. With
    ``affinity`` (an inference worker holding models), a pool other than ``media`` is
    read once more for a job of the same priority that uses those models (``Affinity``).
    """
    if len(pools) == 1 and claimant.policy.aging_secs <= 0:
        return claimant.strict(conn, pools[0])
    heads = [(head, pool) for pool in pools if (head := best_head(conn, pool, claimant.policy)) is not None]
    for head, pool in sorted(heads, key=lambda item: item[0].key()):
        job = claimant.aged(conn, pool, head)
        if job is not None:
            return job
    return None
