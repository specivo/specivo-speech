"""Claims, leases and heartbeats, and the hand-back of a claimed job.

A worker takes a job with ``claim``: the job turns ``running`` with the worker's id in
``claimed_by`` and a lease of ``JOB_LEASE_SECS``. While it works, a ``Heartbeat`` thread
extends the lease every ``JOB_HEARTBEAT_SECS``; each beat is conditional on
``claimed_by``, so a worker whose lease ran out (and whose job the sweep handed on)
learns it at the next beat: the heartbeat stops extending it and ``lost`` is set, and the worker
stops the job and drops its result. A worker without a successful beat for a whole
lease (the database unreachable, or a beat hanging) presumes the lease lost as well.

A worker that is told to stop hands its job back (``hand_back``): ``queued`` again at
once, no attempt spent.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid

from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs, workers
from specivo_speech.store.rows import JobRow

log = logging.getLogger("daemon.claims")


def report_state(worker_id: uuid.UUID, state: str, models: list[str] | None = None) -> None:
    """The worker's own row: ``state``, no current job, and its models when given."""
    with begin() as conn:
        if models is None:
            workers.update_state(conn, worker_id, state=state, current_job_id=None)
        else:
            workers.update_state(conn, worker_id, state=state, current_job_id=None, models=models)


def claim(worker_id: uuid.UUID, config: QueueConfig) -> JobRow | None:
    """Claim the best job of the worker's pools, with its event and the worker's state."""
    with begin() as conn:
        job = jobs.claim_next(conn, pools=config.pools, worker_id=worker_id, lease_secs=config.lease_secs)
        if job is not None:
            tenant = TenantContext(job.tenant_id)
            job_events.add(conn, tenant, job.id, "claimed", {"worker_id": str(worker_id), "pool": job.pool})
            workers.update_state(conn, worker_id, state="busy", current_job_id=job.id)
    return job


def hand_back(job: JobRow, worker_id: uuid.UUID) -> bool:
    """Return ``job`` to the queue without spending an attempt; False when not ours."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        ours = jobs.hand_back(conn, tenant, job.id, worker_id=worker_id)
        if ours:
            job_events.add(conn, tenant, job.id, "handed_back", {"worker_id": str(worker_id)})
    if ours:
        log.info("Job %s handed back to the queue", job.id)
    return ours


class Heartbeat:
    """Extend one claimed job's lease (and the worker's heartbeat) from a background thread.

    Each beat is its own short transaction on the shared engine. A failed beat is logged
    and retried on the next one; after a whole lease without a successful beat the lease
    is presumed lost. Once the job is lost ``lost`` is set and the thread stops
    extending the lease; it only keeps the worker's row alive until it is stopped.
    """

    def __init__(self, tenant: TenantContext, job_id: uuid.UUID, worker_id: uuid.UUID, config: QueueConfig) -> None:
        self._tenant = tenant
        self._job_id = job_id
        self._worker_id = worker_id
        self._config = config
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{str(job_id)[:8]}", daemon=True)
        self._last_ok = time.monotonic()
        self.beats = 0
        self.lost = threading.Event()

    def is_lost(self) -> bool:
        """Lost, or no successful beat for a whole lease (also while a beat hangs)."""
        return self.lost.is_set() or time.monotonic() - self._last_ok > self._config.lease_secs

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
        except Exception as exc:
            log.warning("Worker heartbeat failed: %s", str(exc).strip()[:200])

    def beat(self) -> bool:
        """One beat; False once the job is lost (the caller stops beating)."""
        try:
            with begin(self._tenant) as conn:
                ours = jobs.extend_lease(
                    conn, self._tenant, self._job_id, worker_id=self._worker_id, lease_secs=self._config.lease_secs
                )
                workers.heartbeat(conn, self._worker_id)
        except Exception as exc:
            log.warning("Heartbeat for job %s failed: %s", self._job_id, str(exc).strip()[:200])
            if time.monotonic() - self._last_ok < self._config.lease_secs:
                return True
            log.warning("Job %s: no heartbeat for a whole lease; presuming it lost", self._job_id)
            ours = False
        else:
            self.beats += 1
            self._last_ok = time.monotonic()
            if ours:
                return True
            log.warning("Job %s is no longer ours (its lease ran out and it was handed on)", self._job_id)
        self.lost.set()
        return False
