"""Lease recovery: return jobs whose worker died to the queue, by a housekeeping loop.

The same loop deletes the rows of workers not seen for ``WORKER_ROWS_KEEP_DAYS``, and
runs the other periodic tasks the daemon gives it (``Periodic``: the blob sweep), each
on its own interval.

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
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.failures import WORKER_CRASHED, job_failed
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs, workers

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


# How often the housekeeping loop prunes worker rows.
_PRUNE_EVERY_SECS = 3600.0


@dataclass
class Periodic:
    """A task of the housekeeping loop: ``run`` every ``every_secs`` (checked once per
    lease sweep), the first time ``first_after_secs`` after the start. An error is
    logged and the task runs again at its next time."""

    name: str
    every_secs: float
    run: Callable[[], object]
    first_after_secs: float = 0.0
    next_at: float = field(default=0.0, init=False)

    def start(self, now: float) -> None:
        self.next_at = now + self.first_after_secs

    def run_if_due(self, now: float) -> None:
        if now < self.next_at:
            return
        self.next_at = now + self.every_secs
        try:
            self.run()
        except Exception as exc:
            log.warning("Housekeeping task %s failed: %s", self.name, str(exc).strip()[:200])


class Housekeeper:
    """Run the lease sweep every ``sweep_secs``, prune old worker rows hourly, and run
    the given periodic tasks, in a background thread until stopped."""

    def __init__(self, config: QueueConfig, tasks: Sequence[Periodic] = ()) -> None:
        self._config = config
        self._tasks = list(tasks)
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
        for task in self._tasks:
            task.start(time.monotonic())
        while not self._stop.is_set():
            try:
                recover_expired_leases(self._config.max_lease_losses)
                self.sweeps += 1
                if time.monotonic() >= next_prune:
                    prune_worker_rows(self._config.worker_rows_keep_secs)
                    next_prune = time.monotonic() + _PRUNE_EVERY_SECS
            except Exception as exc:
                log.warning("Housekeeping failed: %s", str(exc).strip()[:200])
            for task in self._tasks:
                if self._stop.is_set():
                    break
                task.run_if_due(time.monotonic())
            self._stop.wait(self._config.sweep_secs)
