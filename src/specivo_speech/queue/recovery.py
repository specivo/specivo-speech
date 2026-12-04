"""Lease recovery: return jobs whose worker died to the queue, by a housekeeping loop.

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

from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.failures import WORKER_CRASHED, job_failed
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs

log = logging.getLogger("daemon.recovery")


def recover_expired_leases(
    max_lease_losses: int, batch: int = 100
) -> list[tuple[jobs.ExpiredLease, jobs.LeaseOutcome]]:
    """One sweep. The expired jobs are found across tenants; each is then recovered in a
    transaction of its own tenant, with its event (and ``job.failed`` at the limit)."""
    with begin() as conn:
        expired = jobs.expired_leases(conn, limit=batch)
    recovered = []
    for found in expired:
        tenant = TenantContext(found.tenant_id)
        with begin(tenant) as conn:
            outcome = jobs.recover_lease(
                conn, tenant, found.id, max_lease_losses=max_lease_losses, error=WORKER_CRASHED
            )
            if outcome is None:
                continue
            data = {"status": outcome.status, "lease_losses": outcome.lease_losses}
            job_events.add(conn, tenant, found.id, "lease_lost", data)
            if outcome.status == "failed":
                job_failed(conn, tenant, found.id, WORKER_CRASHED)
        recovered.append((found, outcome))
        log.warning(
            "Job %s lost its worker (lease ran out): now %s after %d lease losses",
            found.id,
            outcome.status,
            outcome.lease_losses,
        )
    return recovered


class Housekeeper:
    """Run the lease sweep every ``sweep_secs`` in a background thread until stopped."""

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
        while not self._stop.is_set():
            try:
                recover_expired_leases(self._config.max_lease_losses)
                self.sweeps += 1
            except Exception as exc:
                log.warning("Lease sweep failed: %s", str(exc).strip()[:200])
            self._stop.wait(self._config.sweep_secs)
