"""Lease recovery: return jobs whose worker died to the queue, by a loop in every daemon.

The same loop deletes the rows of workers not seen for ``WORKER_ROWS_KEEP_DAYS`` (the newest
of each inference pool stays: ``workers.prune``).
Nothing else runs in it: the slower sweeps (blobs, retention, expired idempotency keys)
run in the housekeeper process, so they never delay the recovery of a job.

Every daemon runs this loop in a thread of its own (``LeaseRecovery``), every
``JOB_SWEEP_SECS``: recovery does not wait for a housekeeper. Several daemons sweeping
at once is safe: each job is recovered under a row lock, with its lease checked again.

A recovered job counts a lease loss, not an attempt (the job did not fail, its worker
stopped: a crash, an out-of-memory kill, a lost host). At ``MAX_LEASE_LOSSES`` it fails
with ``worker_crashed``. A job comes back at most one lease plus one sweep interval
after its worker's last heartbeat.

The local profile (``QueueConfig.only_process``) runs every worker in one process. There an
old lease does not mean a dead worker: a computer that was asleep wakes up with every lease
expired and its worker alive. So its sweep leaves the jobs its workers have in hand
(``IN_HAND``) and only returns one that nobody works on any more (its worker could not write
its end to the database).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Collection, Generator, Sequence
from contextlib import contextmanager

from specivo_speech.core import metrics, pools
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.failures import WORKER_CRASHED, job_cancelled, job_failed
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs, workers

log = logging.getLogger("daemon.recovery")


class JobsInHand:
    """The jobs the workers of this process work on now."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids: set[uuid.UUID] = set()

    @contextmanager
    def working_on(self, job_id: uuid.UUID) -> Generator[None]:
        with self._lock:
            self._ids.add(job_id)
        try:
            yield
        finally:
            with self._lock:
                self._ids.discard(job_id)

    def ids(self) -> frozenset[uuid.UUID]:
        with self._lock:
            return frozenset(self._ids)


IN_HAND = JobsInHand()


def recover_expired_leases(
    max_lease_losses: int, batch: int = 100, spared: Collection[uuid.UUID] = ()
) -> list[tuple[jobs.ExpiredLease, jobs.LeaseOutcome]]:
    """One sweep. The expired jobs are found across tenants; each is then recovered in a
    transaction of its own tenant, with its event (and ``job.failed`` at the limit). A
    job that cannot be recovered now is logged and left for the next sweep. ``spared``: jobs
    left alone although their lease ran out."""
    with begin() as conn:
        expired = jobs.expired_leases(conn, limit=batch)
    recovered = []
    for found in (job for job in expired if job.id not in spared):
        try:
            outcome = _recover_one(found, max_lease_losses)
        except Exception as exc:
            log.warning("Could not recover job %s: %s", found.id, safe_error(exc))
            continue
        if outcome is not None:
            recovered.append((found, outcome))
    return recovered


def take_over(max_lease_losses: int) -> int:
    """Recover at once what earlier processes left behind: every running job's lease ends now
    and every worker row is marked stopped; how many jobs came back. Only for a process that
    knows no other worker runs (the local profile, under the lock of its data directory),
    before it starts its own."""
    with begin() as conn:
        workers.mark_all_stopped(conn)
        left = jobs.end_all_leases(conn)
    recovered = 0
    while found := recover_expired_leases(max_lease_losses):
        recovered += len(found)
    if recovered < left:
        log.warning("%d of %d jobs left running come back with a later sweep", left - recovered, left)
    return recovered


# How a recovered job can end here (else it is queued again).
_ENDINGS = ("failed", "cancelled")


def prime_metrics(worker_pools: Sequence[str] = ()) -> None:
    """What a lease recovery counts, at 0: every daemon recovers the jobs of every pool
    (``jobs.expired_leases`` has no pool filter), so these cover the built-in pools and the
    daemon's own (another daemon's inference pool is not known here)."""
    covered = tuple(dict.fromkeys((*pools.ALL, *worker_pools)))
    pairs = pools.job_types_in(covered)
    metrics.prime(metrics.LEASE_LOSSES, [(pool,) for pool in covered])
    metrics.prime(metrics.JOBS_FINISHED, [(kind, status, pool) for kind, pool in pairs for status in _ENDINGS])
    metrics.prime(metrics.JOB_FAILURES, [(kind, pool, str(WORKER_CRASHED["code"]), "failed") for kind, pool in pairs])


def _recover_one(found: jobs.ExpiredLease, max_lease_losses: int) -> jobs.LeaseOutcome | None:
    tenant = TenantContext(found.tenant_id)
    with begin(tenant) as conn:
        outcome = jobs.recover_lease(conn, tenant, found.id, max_lease_losses=max_lease_losses, error=WORKER_CRASHED)
        if outcome is None:
            return None
        job_events.add(
            conn, tenant, found.id, "lease_lost", {"status": outcome.status, "lease_losses": outcome.lease_losses}
        )
        if outcome.status == "failed":
            job_failed(conn, tenant, found.id, WORKER_CRASHED)
        elif outcome.status == "cancelled":
            job_cancelled(conn, tenant, found.id, "lease_lost")
    pool = metrics.label(found.pool)
    metrics.LEASE_LOSSES.labels(pool).inc()
    if outcome.status != "queued":  # the job ended here, not on a worker
        job_type = metrics.label(found.type)
        metrics.JOBS_FINISHED.labels(job_type, outcome.status, pool).inc()
        if outcome.status == "failed":
            metrics.JOB_FAILURES.labels(job_type, pool, WORKER_CRASHED["code"], "failed").inc()
    log.warning(
        "Job %s lost its worker (lease ran out): now %s after %d lease losses",
        found.id,
        outcome.status,
        outcome.lease_losses,
    )
    return outcome


def prune_worker_rows(older_than_secs: float) -> int:
    with begin() as conn:
        removed = workers.prune(conn, older_than_secs)
    if removed:
        log.info("Removed %d rows of workers not seen for %.0f days", removed, older_than_secs / 86400)
    return removed


# How often the loop prunes worker rows.
_PRUNE_EVERY_SECS = 3600.0


class LeaseRecovery:
    """Run the lease sweep every ``sweep_secs`` (and prune old worker rows hourly) in a
    background thread until stopped."""

    def __init__(self, config: QueueConfig) -> None:
        self._config = config
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="lease-recovery", daemon=True)
        self.sweeps = 0

    def start(self) -> LeaseRecovery:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=10)

    def _run(self) -> None:
        next_prune = 0.0
        while not self._stop.is_set():
            try:
                spared = IN_HAND.ids() if self._config.only_process else ()
                recover_expired_leases(self._config.max_lease_losses, spared=spared)
                self.sweeps += 1
                if time.monotonic() >= next_prune:
                    prune_worker_rows(self._config.worker_rows_keep_secs)
                    next_prune = time.monotonic() + _PRUNE_EVERY_SECS
            except Exception as exc:
                log.warning("Lease recovery failed: %s", safe_error(exc))
            self._stop.wait(self._config.sweep_secs)
