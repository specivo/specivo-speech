"""Lease recovery: return jobs whose worker died to the queue, by a housekeeping loop.

The same loop deletes the rows of workers not seen for ``WORKER_ROWS_KEEP_DAYS``.
Nothing else runs in it: slower periodic work (the blob sweep) has a thread of its own,
so it never delays the recovery of a job.

There is no separate housekeeper process yet, so every daemon runs this loop in a
thread of its own (``Housekeeper``), every ``JOB_SWEEP_SECS``. Several daemons sweeping
at once is safe: each job is recovered under a row lock, with its lease checked again.

A recovered job counts a lease loss, not an attempt (the job did not fail, its worker
stopped: a crash, an out-of-memory kill, a lost host). At ``MAX_LEASE_LOSSES`` it fails
with ``worker_crashed``. A job comes back at most one lease plus one sweep interval
after its worker's last heartbeat.
"""

from __future__ import annotations

import logging
import threading
import time

from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.failures import WORKER_CRASHED, job_cancelled, job_failed
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import idempotency, job_events, jobs, workers

log = logging.getLogger("daemon.recovery")


def recover_expired_leases(
    max_lease_losses: int, batch: int = 100
) -> list[tuple[jobs.ExpiredLease, jobs.LeaseOutcome]]:
    """One sweep. The expired jobs are found across tenants; each is then recovered in a
    transaction of its own tenant, with its event (and ``job.failed`` at the limit). A
    job that cannot be recovered now is logged and left for the next sweep."""
    with begin() as conn:
        expired = jobs.expired_leases(conn, limit=batch)
    recovered = []
    for found in expired:
        try:
            outcome = _recover_one(found, max_lease_losses)
        except Exception as exc:
            log.warning("Could not recover job %s: %s", found.id, str(exc).strip()[:200])
            continue
        if outcome is not None:
            recovered.append((found, outcome))
    return recovered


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


def purge_idempotency_keys(batch: int = 1000, max_batches: int = 20) -> int:
    """Delete expired ``Idempotency-Key`` records of every tenant, in bounded batches."""
    removed = 0
    for _ in range(max_batches):
        with begin() as conn:
            gone = idempotency.delete_expired(conn, batch)
        removed += gone
        if gone < batch:
            break
    if removed:
        log.info("Removed %d expired idempotency keys", removed)
    return removed


# How often the housekeeping loop prunes worker rows and expired idempotency keys.
_PRUNE_EVERY_SECS = 3600.0


class Housekeeper:
    """Run the lease sweep every ``sweep_secs`` (and prune old worker rows and expired
    idempotency keys hourly) in a background thread until stopped."""

    def __init__(self, config: QueueConfig) -> None:
        self._config = config
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="housekeeper", daemon=True)
        self.sweeps = 0

    def start(self) -> Housekeeper:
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
                recover_expired_leases(self._config.max_lease_losses)
                self.sweeps += 1
                if time.monotonic() >= next_prune:
                    prune_worker_rows(self._config.worker_rows_keep_secs)
                    purge_idempotency_keys()
                    next_prune = time.monotonic() + _PRUNE_EVERY_SECS
            except Exception as exc:
                log.warning("Housekeeping failed: %s", str(exc).strip()[:200])
            self._stop.wait(self._config.sweep_secs)
