"""The claim: which queued job a worker takes next (the queue's order).

A job is claimable when it is ``queued`` in one of the worker's pools and not parked
(``store.repos.parking``), its ``run_after`` has come, its tenant is active, and its
tenant runs fewer jobs in that pool than its running limit (``ClaimPolicy.max_running``, or
the tenant's own ``max_running_jobs`` quota). The order is the job's **effective
priority** (high first), then the time it became claimable (``run_after``), then its age
(UUID v7 id). The effective priority is the job's priority plus one for every
``ClaimPolicy.aging_secs`` it has been claimable, at most 9 (ageing: a low priority is
delayed, never stuck behind a stream of higher ones).

Every read keeps the index-ordered plan of ``ix_jobs_claim`` (``Limit -> LockRows ->
Index Scan``). The tenants at their running limit in a pool are read first, once per
claim, from the running jobs only (``ix_jobs_running``); the queue read then skips their
jobs with a per-row ``tenant_id <> ALL(...)`` and checks the tenant's status with a
correlated ``EXISTS`` (a primary-key probe): never a join, a sort or a count per queued
row. With ageing the claim reads the head of each of the 10 priorities (one index probe
each), picks the best by effective priority, and claims it by id with ``SKIP LOCKED``;
when another worker took it meanwhile it tries again, then falls back to the strict
order.

The running limit is soft: claims of the same tenant at the same moment each see the
count before the others and may pass it by the number of such claims.

**Tenant turns** (``Turns``, the ``media`` pool; added in 0.3.0). The running limit
does nothing for a pool of one worker that runs one job at a time: between two jobs the
tenant runs none, so a tenant that queued many conversions keeps every other tenant's
media work (a transcription's prepare, too) behind them in queue order. So a worker
remembers the tenants it served last in the pool, and a tenant it served yields its
turn: when the pool's best job belongs to one of them, the claim reads the best job of
the other tenants (the recently served excluded per row, as for the running limit) and
takes it when its effective priority is as high. The most recently served tenants are
excluded longest, so the tenants waiting are served in turn (round robin within a
priority); priorities and ageing still decide first. Each extra read is one more
index-ordered read of ``ix_jobs_claim``, at most ``len(recent) + 1`` of them.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Select, case, exists, func, literal_column, select, union_all, update

from specivo_speech.core.pools import MEDIA as MEDIA_POOL
from specivo_speech.core.quotas import MAX_RUNNING_JOBS, PRIORITY_RANGE, aged_priority
from specivo_speech.store.repos import clock
from specivo_speech.store.repos._rows import one_or_none
from specivo_speech.store.repos.jobs import COLUMNS
from specivo_speech.store.rows import JobRow
from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.tables import jobs, tenants
from specivo_speech.store.types import json_is_number, utc_after, utcnow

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


@dataclass(frozen=True)
class Lane:
    """One pool as a claim reads it: the tenants that may not start another job in it now
    (at their running limit), read once per claim."""

    pool: str
    blocked: tuple[uuid.UUID, ...] = ()


def _at_limit(conn: Connection, pool: str, policy: ClaimPolicy) -> tuple[uuid.UUID, ...]:
    """The tenants running at least their limit of jobs in ``pool`` (through
    ``ix_jobs_running``: only running jobs are read, never the queue)."""
    own = tenants.c.quotas[MAX_RUNNING_JOBS]
    limit = func.coalesce(case((json_is_number(own), own.as_float()), else_=None), policy.max_running)
    stmt = (
        select(jobs.c.tenant_id)
        .join(tenants, tenants.c.id == jobs.c.tenant_id)
        .where(jobs.c.status == _RUNNING, jobs.c.pool == pool)
        .group_by(jobs.c.tenant_id, tenants.c.quotas)
        .having(limit > 0, func.count() >= limit)
    )
    return tuple(conn.execute(stmt).scalars())


def _claimable(lane: Lane) -> Select:
    """The claimable jobs of one pool in strict order (priority, ``run_after``, id): the
    order of ``ix_jobs_claim``. With one pool as an equality PostgreSQL reads the index in
    this order and stops at the first row that passes the filters, however many wait;
    the tenant's status (a primary-key probe) and the blocked tenants are per-row filters."""
    active = exists().where(tenants.c.id == jobs.c.tenant_id, tenants.c.status == _ACTIVE).correlate(jobs)
    stmt = select(jobs.c.id, jobs.c.priority, jobs.c.run_after, jobs.c.tenant_id).where(
        jobs.c.status == _QUEUED,
        jobs.c.parked_at.is_(None),
        jobs.c.pool == lane.pool,
        jobs.c.run_after <= utcnow(),
        active,
    )
    if lane.blocked:
        stmt = stmt.where(jobs.c.tenant_id.not_in(lane.blocked))
    return stmt.order_by(jobs.c.priority.desc(), jobs.c.run_after, jobs.c.id).limit(1)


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
    tenant_id: uuid.UUID | None = None

    def key(self) -> tuple[int, datetime, uuid.UUID]:
        return (-self.effective, self.run_after, self.id)


def _level_heads(conn: Connection, lane: Lane) -> list[Any]:
    """The first claimable job of each priority (one index probe per priority)."""
    probes = [_claimable(lane).where(jobs.c.priority == level).subquery() for level in PRIORITY_RANGE]
    return list(conn.execute(union_all(*(select(probe) for probe in probes))))


def _best_head(conn: Connection, lane: Lane, policy: ClaimPolicy) -> Head | None:
    """The pool's best claimable job by effective priority (strict order without ageing)."""
    if policy.aging_secs <= 0:
        row = conn.execute(_claimable(lane)).first()
        return None if row is None else Head(row.id, row.priority, row.priority, row.run_after, True, row.tenant_id)
    rows = _level_heads(conn, lane)
    if not rows:
        return None
    now = clock.now(conn)
    strict = max(rows, key=lambda r: r.priority)
    heads = [
        Head(
            r.id,
            r.priority,
            aged_priority(r.priority, (now - r.run_after).total_seconds(), policy.aging_secs),
            r.run_after,
            False,
            r.tenant_id,
        )
        for r in rows
    ]
    best = min(heads, key=Head.key)
    return replace(best, strict=best.id == strict.id)


# -- tenant turns ----------------------------------------------------------------------


@dataclass(frozen=True)
class Turns:
    """The tenants a worker served last in each pool, the most recent last (see the
    module's docstring). Only pools listed here take turns."""

    recent: dict[str, tuple[uuid.UUID, ...]]

    def of(self, pool: str) -> tuple[uuid.UUID, ...]:
        return self.recent.get(pool, ())


def _yield_turn(conn: Connection, lane: Lane, policy: ClaimPolicy, head: Head, recent: tuple[uuid.UUID, ...]) -> Head:
    """The best job of a tenant whose turn it is: ``head`` unless its tenant was served
    recently and another tenant has a job of the same effective priority."""
    if head.tenant_id not in recent:
        return head
    others = _best_head(conn, replace(lane, blocked=(*lane.blocked, head.tenant_id)), policy)
    if others is None or others.effective < head.effective:
        return head  # nobody else waits at this priority: no extra rounds
    for size in range(len(recent), 0, -1):
        excluded = recent[-size:]  # the most recently served first, fewer each round
        if head.tenant_id not in excluded:
            break
        found = (
            others
            if excluded == (head.tenant_id,)
            else _best_head(conn, replace(lane, blocked=(*lane.blocked, *excluded)), policy)
        )
        if found is not None and found.effective >= head.effective:
            return replace(found, strict=False)
    return head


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


def _affine_choice(conn: Connection, lane: Lane, affinity: Affinity) -> uuid.UUID | None:
    """The job affinity prefers over the pool's best one, or None (take the best)."""
    recognizer = jobs.c.primary_model_id  # the plan's recogniser
    aligners = jobs.c.plan[("stages", "alignment", "models")]
    overdue = jobs.c.run_after <= utc_after(-affinity.max_skip_secs)
    stmt = (
        _claimable(lane)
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
    turns: Turns | None = None

    def head(self, conn: Connection, lane: Lane) -> Head | None:
        """The pool's best job by effective priority, after tenant turns."""
        head = _best_head(conn, lane, self.policy)
        recent = self.turns.of(lane.pool) if self.turns is not None else ()
        if head is None or not recent:
            return head
        return _yield_turn(conn, lane, self.policy, head, recent)

    def take(self, conn: Connection, lane: Lane, job_id: uuid.UUID | None = None) -> JobRow | None:
        """Claim the pool's best claimable job in strict order, or ``job_id`` when it is
        still claimable."""
        candidate = _claimable(lane).with_only_columns(jobs.c.id)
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

    def strict(self, conn: Connection, lane: Lane) -> JobRow | None:
        """The pool's best job in strict order, or the one affinity prefers within its priority."""
        affinity = self.affinity
        if affinity is not None and affinity.held and affinity.max_skip_secs > 0 and lane.pool != MEDIA_POOL:
            chosen = _affine_choice(conn, lane, affinity)
            if chosen is not None:
                job = self.take(conn, lane, chosen)
                if job is not None:
                    return job
        return self.take(conn, lane)

    def aged(self, conn: Connection, lane: Lane, head: Head | None) -> JobRow | None:
        """The best job by effective priority, claimed by id; another round when it was
        taken meanwhile, then the strict order."""
        for _ in range(_AGED_ATTEMPTS):
            if head is None:
                return None
            if head.strict:
                return self.strict(conn, lane)
            job = self.take(conn, lane, head.id)
            if job is not None:
                return job
            head = self.head(conn, lane)  # taken meanwhile: read again, tenant turns included
        return self.strict(conn, lane)


@cross_tenant
def claim_next(conn: Connection, pools: Sequence[str], claimant: Claimant) -> JobRow | None:
    """Take the best claimable job of ``pools`` (see the module's docstring).

    ``SKIP LOCKED``: concurrent workers never wait for or take the same row. With several
    pools (or with ageing), each pool's best job is read first (no lock); the pools are
    then tried best head first, so the effective priority decides across pools. With
    ``affinity`` (an inference worker holding models), a pool other than ``media`` is
    read once more for a job of the same priority that uses those models (``Affinity``).
    """
    policy = claimant.policy
    lanes = [Lane(pool, _at_limit(conn, pool, policy)) for pool in pools]
    turns = claimant.turns
    if len(lanes) == 1 and policy.aging_secs <= 0 and (turns is None or not turns.of(lanes[0].pool)):
        return claimant.strict(conn, lanes[0])
    heads = [(head, one) for one in lanes if (head := claimant.head(conn, one)) is not None]
    for head, one in sorted(heads, key=lambda item: item[0].key()):
        job = claimant.aged(conn, one, head)
        if job is not None:
            return job
    return None
