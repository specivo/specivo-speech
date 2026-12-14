"""Claims, leases and heartbeats, and the hand-back of a claimed job.

A worker takes a job with ``claim``: the job turns ``running`` with the worker's id in
``claimed_by`` and a lease of ``JOB_LEASE_SECS``. While it works, a ``Heartbeat`` thread
extends the lease every ``JOB_HEARTBEAT_SECS``; each beat is conditional on
``claimed_by``, so a worker whose lease ran out (and whose job the sweep handed on)
learns it at the next beat: the heartbeat stops extending it and ``lost`` is set, and the worker
stops the job and drops its result. A worker without a successful beat for a whole
lease (the database unreachable, or a beat hanging) presumes the lease lost as well.

A worker that is told to stop hands its job back (``hand_back``): ``queued`` again at
once, no attempt spent; ``cancelled`` instead when a cancel was requested. A beat also
reports a requested cancel (``cancel_requested``): the worker then stops the job at its
next safe point and ends it with ``end_cancelled``.

A job whose next stage runs in another pool is handed over (``hand_over``): queued in
that pool, in the transaction that records the finished stage.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import Connection

from specivo_speech.core import metrics, pools
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import HandOverLimit
from specivo_speech.core.observability import HEARTBEATS
from specivo_speech.core.quotas import aged_priority
from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.failures import job_cancelled
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import claiming, job_events, jobs, workers
from specivo_speech.store.rows import JobRow

log = logging.getLogger("daemon.claims")

# Why a job must stop (the supervisor's stop reasons; see workers.supervisor).
LEASE_LOST = "lease_lost"
CANCELLED = "cancelled"


def report_state(
    worker_id: uuid.UUID, state: str, models: list[str] | None = None, installed: list[str] | None = None
) -> None:
    """The worker's own row: ``state``, no current job, and its loaded and installed
    models when given."""
    given = {k: v for k, v in (("models", models), ("installed", installed)) if v is not None}
    with begin() as conn:
        workers.update_state(conn, worker_id, state=state, current_job_id=None, **given)
    if state == "stopped":
        HEARTBEATS.stopped()
    else:
        HEARTBEATS.beat()


# The pools whose tenants take turns (``claiming.Turns``): conversions, edits and the
# prepare stage share the media pool, often with one worker.
TURN_POOLS = (pools.MEDIA,)


@dataclass
class TenantTurns:
    """The tenants this worker served last in each pool of ``TURN_POOLS``, at most
    ``size`` per pool, the most recent last. In memory: a restart forgets them, and each
    worker keeps its own (with several workers, the running limit spreads tenants too)."""

    size: int
    recent: dict[str, tuple[uuid.UUID, ...]] = field(default_factory=dict)

    def served(self, pool: str, tenant_id: uuid.UUID) -> None:
        if self.size <= 0 or pool not in TURN_POOLS:
            return
        kept = tuple(t for t in self.recent.get(pool, ()) if t != tenant_id)
        self.recent[pool] = (*kept, tenant_id)[-self.size :]

    def snapshot(self) -> claiming.Turns | None:
        return claiming.Turns(dict(self.recent)) if self.size > 0 and self.recent else None


def claim(
    worker_id: uuid.UUID, config: QueueConfig, held: Sequence[str] = (), turns: TenantTurns | None = None
) -> JobRow | None:
    """Claim the best job of the worker's pools, with its event and the worker's state.
    ``held``: the models the worker has loaded, for affinity (``claiming.Affinity``);
    ``turns``: the tenants it served last, which yield their turn (``claiming.Turns``)."""
    claimant = claiming.Claimant(
        worker_id,
        config.lease_secs,
        claiming.Affinity(frozenset(held), config.affinity_max_skip_secs, config.affinity_window),
        claiming.ClaimPolicy(config.aging_secs, config.max_running_per_tenant),
        turns.snapshot() if turns is not None else None,
    )
    with begin() as conn:
        job = claiming.claim_next(conn, config.pools, claimant)
        if job is not None:
            tenant = TenantContext(job.tenant_id)
            waited = queue_wait_secs(job)
            data = {"worker_id": str(worker_id), "pool": job.pool, "wait_ms": round(waited * 1000)}
            job_events.add(conn, tenant, job.id, "claimed", data)
            workers.update_state(conn, worker_id, state="busy", current_job_id=job.id)
    if job is not None:
        _count_claim(job, waited, config.aging_secs)
        if turns is not None:
            turns.served(job.pool, job.tenant_id)
    return job


def queue_wait_secs(job: JobRow) -> float:
    """How long the claimed job waited in its pool: from ``run_after`` (it became
    claimable there) to its claim (``started_at``), both from the database's clock."""
    if job.started_at is None:
        return 0.0
    return max(0.0, (job.started_at - job.run_after).total_seconds())


def aged_label(aged: bool) -> str:
    """``speech_job_claims_total{aged}``."""
    return "true" if aged else "false"


def _count_claim(job: JobRow, waited: float, aging_secs: float) -> None:
    pool, kind = metrics.label(job.pool), metrics.label(job.type)
    metrics.QUEUE_WAIT.labels(kind, pool).observe(waited)
    aged = aging_secs > 0 and aged_priority(job.priority, waited, aging_secs) > job.priority
    metrics.JOB_CLAIMS.labels(pool, aged_label(aged)).inc()


def hand_back(job: JobRow, worker_id: uuid.UUID) -> bool:
    """Return ``job`` to the queue without spending an attempt (or end it ``cancelled``
    when a cancel was requested); False when not ours."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        outcome = jobs.hand_back(conn, tenant, job.id, worker_id=worker_id)
        if outcome is not None:
            job_events.add(conn, tenant, job.id, "handed_back", {"worker_id": str(worker_id)})
            if outcome.status == "cancelled":
                job_cancelled(conn, tenant, job.id, "hand_back")
    if outcome is not None:
        metrics.HANDBACKS.labels(metrics.label(job.pool)).inc()
        if outcome.status == "cancelled":
            metrics.JOBS_FINISHED.labels(metrics.label(job.type), "cancelled", metrics.label(job.pool)).inc()
        log.info("Job %s handed back (now %s)", job.id, outcome.status)
    return outcome is not None


def hand_over(job: JobRow, worker_id: uuid.UUID, pool: str, conn: Connection) -> str | None:
    """Queue ``job`` in ``pool`` for its next stage, inside the caller's transaction (the
    one that records the stage's output). Returns the job's new status (``queued``, or
    ``cancelled`` when a cancel was requested); None when the job is no longer ours.
    Raises ``HandOverLimit`` for a job that moved ``MAX_HANDOVERS`` times already."""
    if job.handovers >= pools.MAX_HANDOVERS:
        raise HandOverLimit(f"job {job.id} moved between pools {job.handovers} times")
    tenant = TenantContext(job.tenant_id)
    outcome = jobs.hand_over(conn, tenant, job.id, worker_id=worker_id, pool=pool)
    if outcome is None:
        return None
    job_events.add(conn, tenant, job.id, "handed_over", {"worker_id": str(worker_id), "pool": pool})
    if outcome.status == "cancelled":
        job_cancelled(conn, tenant, job.id, "hand_over")
    return outcome.status


def end_cancelled(job: JobRow, worker_id: uuid.UUID) -> bool:
    """The job stopped at a safe point because its cancel was requested: ``cancelled``.
    False when it is no longer ours."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        ours = jobs.end_cancelled(conn, tenant, job.id, worker_id=worker_id)
        if ours:
            job_cancelled(conn, tenant, job.id, "worker")
    if ours:
        metrics.JOBS_FINISHED.labels(metrics.label(job.type), "cancelled", metrics.label(job.pool)).inc()
        log.info("Job %s cancelled", job.id)
    return ours


class Heartbeat:
    """Extend one claimed job's lease (and the worker's heartbeat) from a background thread.

    Each beat is its own short transaction on the shared engine. A failed beat is logged
    and retried on the next one; after a whole lease without a successful beat the lease
    is presumed lost. Once the job is lost ``lost`` is set and the thread stops
    extending the lease; it only keeps the worker's row alive until it is stopped.
    """

    def __init__(
        self,
        tenant: TenantContext,
        job_id: uuid.UUID,
        worker_id: uuid.UUID,
        config: QueueConfig,
        on_beat: Callable[[], None] | None = None,
    ) -> None:
        self._tenant = tenant
        # Called after every beat of the worker's row (the worker marks its scratch
        # directory alive); its errors are logged, never raised.
        self._on_beat = on_beat
        self._job_id = job_id
        self._worker_id = worker_id
        self._config = config
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{str(job_id)[:8]}", daemon=True)
        self._last_ok = time.monotonic()
        self.beats = 0
        self.lost = threading.Event()
        self.cancel_requested = threading.Event()

    def is_lost(self) -> bool:
        """Lost, or no successful beat for a whole lease (also while a beat hangs)."""
        return self.lost.is_set() or time.monotonic() - self._last_ok > self._config.lease_secs

    def stop_reason(self) -> str | None:
        """Why the job must stop now: ``lease_lost``, ``cancelled``, or None."""
        if self.is_lost():
            return LEASE_LOST
        if self.cancel_requested.is_set():
            return CANCELLED
        return None

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.wait(self._config.heartbeat_secs):
            if self.lost.is_set():
                self._worker_alive()
            else:
                self.beat()

    def _worker_alive(self) -> None:
        """After the lease is lost the job may still run on (a transcription is not
        interrupted): keep the worker's own row alive meanwhile, not the job's lease."""
        try:
            with begin() as conn:
                workers.heartbeat(conn, self._worker_id)
            HEARTBEATS.beat()
        except Exception as exc:
            log.warning("Worker heartbeat failed: %s", safe_error(exc))
        self._call_on_beat()

    def _call_on_beat(self) -> None:
        if self._on_beat is None:
            return
        try:
            self._on_beat()
        except Exception as exc:
            log.warning("Heartbeat hook failed: %s", safe_error(exc))

    def beat(self) -> bool:
        """One beat; False once the job is lost (the caller stops beating)."""
        try:
            with begin(self._tenant) as conn:
                answer = jobs.extend_lease(
                    conn, self._tenant, self._job_id, worker_id=self._worker_id, lease_secs=self._config.lease_secs
                )
                workers.heartbeat(conn, self._worker_id)
            ours = answer.ours
            if answer.cancel_requested:
                self.cancel_requested.set()
        except Exception as exc:
            log.warning("Heartbeat for job %s failed: %s", self._job_id, safe_error(exc))
            if time.monotonic() - self._last_ok < self._config.lease_secs:
                return True
            log.warning("Job %s: no heartbeat for a whole lease; presuming it lost", self._job_id)
            ours = False
        else:
            self.beats += 1
            self._last_ok = time.monotonic()
            HEARTBEATS.beat()
            self._call_on_beat()
            if ours:
                return True
            log.warning("Job %s is no longer ours (its lease ran out and it was handed on)", self._job_id)
        self.lost.set()
        return False
