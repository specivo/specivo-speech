"""Worker loop of the batch daemon: sweep, claim, process, record, one job at a time.

Every database step is its own short transaction on the shared engine (no transaction
stays open while a model loads or transcribes). When the database is unreachable the
loop waits and retries with a growing delay; a failure that could not be recorded is
kept and recorded once the database is back, so the job does not stay claimed until
its lease runs out.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.exc import DBAPIError, OperationalError

from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue import claims
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs, workers
from specivo_speech.store.rows import JobRow
from specivo_speech.workers.transcribe_job import Dirs, LostClaim, process

log = logging.getLogger("daemon.worker")

POOL = "default"
_MAX_RECONNECT_DELAY = 30.0


def _db_unreachable(exc: BaseException) -> bool:
    """A lost or refused connection (worth waiting for), not a failed statement."""
    return isinstance(exc, OperationalError) or (isinstance(exc, DBAPIError) and exc.connection_invalidated)


@dataclass
class Worker:
    worker_id: uuid.UUID
    manager: Any
    dirs: Dirs
    recovery: claims.RecoveryConfig = field(default_factory=claims.RecoveryConfig)
    idle_unload_secs: float = 0
    idle_sleep: float = 5.0
    reconnect_delay: float = 2.0
    pool: str = POOL
    # A failure that could not be written yet: (job, error).
    unrecorded: tuple[JobRow, Exception] | None = None
    last_sweep: float = 0.0
    last_work: float = field(default_factory=time.monotonic)
    last_beat: float = 0.0

    # -- the loop ------------------------------------------------------------

    def run(self, shutdown: threading.Event) -> None:
        log.info("Worker loop started (worker %s)", self.worker_id)
        delay = self.reconnect_delay
        while not shutdown.is_set():
            try:
                self.round(shutdown)
                delay = self.reconnect_delay
            except Exception as exc:
                if _db_unreachable(exc):
                    log.warning("Database unreachable (%s); retrying in %.0fs", str(exc).strip()[:200], delay)
                    shutdown.wait(timeout=delay)
                    delay = min(delay * 2, _MAX_RECONNECT_DELAY)
                else:
                    log.exception("Worker loop error: %s", exc)
                    shutdown.wait(timeout=self.idle_sleep)
        log.info("Shutdown requested; worker loop stops")

    def round(self, shutdown: threading.Event) -> bool:
        """One pass: overdue bookkeeping, then at most one job. True when a job ran."""
        if self.unrecorded is not None:
            job, error = self.unrecorded
            self.record_failure(job, error)
            self.unrecorded = None
        now = time.monotonic()
        if now - self.last_sweep >= self.recovery.sweep_every_secs:
            self.sweep()
            self.last_sweep = now
        job = self.claim()
        if job is None:
            self.idle()
            shutdown.wait(timeout=self.idle_sleep)
            return False
        self.work_on(job)
        self.last_work = time.monotonic()
        return True

    # -- steps ---------------------------------------------------------------

    def sweep(self) -> None:
        """Return jobs whose lease ran out (their worker stopped) to the queue.

        One cross-tenant statement recovers the jobs; their events are written per
        tenant, each in its own short transaction opened for that tenant.
        """
        with begin() as conn:
            recovered = jobs.recover_expired(conn)
        by_tenant: dict[uuid.UUID, list[jobs.RecoveredJob]] = {}
        for r in recovered:
            by_tenant.setdefault(r.tenant_id, []).append(r)
        for tenant_id, rows in by_tenant.items():
            tenant = TenantContext(tenant_id)
            with begin(tenant) as conn:
                for r in rows:
                    job_events.add(conn, tenant, r.id, "recovered", {"status": r.status, "attempts": r.attempts})
        for r in recovered:
            log.warning("Recovered job %s (lease ran out): now %s after %d attempts", r.id, r.status, r.attempts)

    def claim(self) -> JobRow | None:
        with begin() as conn:
            job = jobs.claim_next(conn, pool=self.pool, worker_id=self.worker_id, lease_secs=self.recovery.stale_secs)
            if job is not None:
                job_events.add(
                    conn, TenantContext(job.tenant_id), job.id, "claimed", {"worker_id": str(self.worker_id)}
                )
                workers.update_state(conn, self.worker_id, state="busy", current_job_id=job.id)
        return job

    def idle(self) -> None:
        self._maybe_unload()
        now = time.monotonic()
        if now - self.last_beat >= self.recovery.heartbeat_secs:
            with begin() as conn:
                workers.update_state(conn, self.worker_id, state="idle", current_job_id=None, models=self._models())
            self.last_beat = now

    def work_on(self, job: JobRow) -> None:
        log.info("Processing job %s (tenant %s)", job.id, job.tenant_id)
        tenant = TenantContext(job.tenant_id)
        try:
            with claims.Heartbeat(tenant, job.id, self.worker_id, self.recovery):
                process(job, self.manager, self.worker_id, self.dirs)
        except LostClaim:
            log.warning("Job %s is no longer ours (handed on or deleted); its result is dropped", job.id)
        except Exception as exc:
            # The full text stays in this log; the job records a code and a fixed message.
            log.exception("Job %s failed: %s", job.id, exc)
            self._record_or_keep(job, exc)
        self._back_to_idle()

    def record_failure(self, job: JobRow, error: Exception) -> None:
        tenant = TenantContext(job.tenant_id)
        details = claims.client_error(error)
        retryable = bool(details["retryable"])
        with begin(tenant) as conn:
            failure = jobs.Failure(error=details, retryable=retryable, backoff=self.recovery.backoff_for)
            outcome = jobs.record_failure(conn, tenant, job.id, worker_id=self.worker_id, failure=failure)
            if outcome is not None:
                kind = "retry_scheduled" if outcome.status == "queued" else "failed"
                job_events.add(
                    conn, tenant, job.id, kind, {"attempts": outcome.attempts, "delay_secs": outcome.delay_secs}
                )
        if outcome is not None and outcome.status == "queued":
            log.warning(
                "Job %s will be retried in %ds (attempt %d failed)", job.id, outcome.delay_secs, outcome.attempts
            )

    # -- helpers -------------------------------------------------------------

    def _record_or_keep(self, job: JobRow, error: Exception) -> None:
        try:
            self.record_failure(job, error)
        except Exception as inner:
            if not _db_unreachable(inner):
                raise
            log.warning("Database unreachable while recording the failure of job %s; recording it later", job.id)
            self.unrecorded = (job, error)

    def _back_to_idle(self) -> None:
        try:
            with begin() as conn:
                workers.update_state(conn, self.worker_id, state="idle", current_job_id=None, models=self._models())
            self.last_beat = time.monotonic()
        except Exception as exc:
            log.warning("Could not reset the worker state: %s", exc)

    def _models(self) -> list[str]:
        current = self.manager.current_id()
        return [current] if current else []

    def _maybe_unload(self) -> None:
        """Release the resident model after ``idle_unload_secs`` without work (0: never)."""
        if self.idle_unload_secs <= 0 or self.manager.current_id() is None:
            return
        idle_for = time.monotonic() - self.last_work
        if idle_for < self.idle_unload_secs:
            return
        model_id = self.manager.current_id()
        self.manager.release()
        self.last_beat = 0.0  # report the change with the next beat
        log.info("Model %s unloaded after %.0fs without work", model_id, idle_for)
