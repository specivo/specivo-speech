"""Worker loop of the batch daemon: claim, process, record, one job at a time.

What a claimed job runs depends on its type and the pool it was claimed from: a
conversion (always in ``media``) runs ``workers.conversion_job`` and an edit (always in
``media``) ``workers.edit_job`` (ffmpeg, no model); a
transcription in ``media`` runs the ``prepare`` stage (``workers.media_job``: ffmpeg, no
model), in any other pool the recognition (``workers.transcribe_job``: the model, no
ffmpeg). A stage that ends with
the job handed over to another pool (``HandedOver``) is neither a success nor a failure
of the job here.

Every database step is its own short transaction on the shared engine (no transaction
stays open while a model loads or transcribes). The job runs in a thread of its own
(``workers.supervisor``) while the loop watches its lease and the shutdown flag:

- a lost lease stops the job at its next safe point and drops its result;
- a requested cancel (seen by the heartbeat) stops the job at its next safe point and
  ends it ``cancelled``; a job already storing its result finishes instead;
- a shutdown (SIGTERM, SIGINT) stops claiming, lets the job stop at a safe point or
  finish within ``WORKER_SHUTDOWN_GRACE_SECS`` (plus ``WORKER_FINISH_GRACE_SECS`` when
  it is already storing its result), and otherwise hands it back (no attempt spent)
  and leaves it (``abandoned``; the process then exits). ``hurry`` (a second signal)
  hands it back at once.

One job at a time is deliberate: throughput comes from batching chunks inside a job, and
the model pool keeps several models loaded between jobs rather than running jobs side by
side. Every worker write is conditional on ``claimed_by``, which is enough because no
second thread of this worker can hold a claim; running jobs concurrently would need a
fencing token per claim first. The claim passes the pool's loaded models (affinity: a
job whose models are loaded is preferred within its priority, never for longer than
``CLAIM_AFFINITY_MAX_SKIP_SECS``). When a claim finds no job, models unused for
``MODEL_IDLE_UNLOAD_SECS`` are unloaded.

Without a job the loop waits for a notification or the next poll. When the database is
unreachable it waits and retries with a growing delay; a failure that could not be
recorded is kept and recorded once the database is back, so the job does not stay
claimed until its lease runs out. Expired leases of other workers are recovered by the
housekeeping loop (``queue.recovery``), not here.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from specivo_speech.blob import scratch
from specivo_speech.blob.base import BlobStore
from specivo_speech.core import logs, metrics, pools, tracing
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.queue import claims, failures, recovery
from specivo_speech.queue.claims import CANCELLED, LEASE_LOST
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.wakeup import PollingWaiter, Waiter
from specivo_speech.stages.errors import StageStopped
from specivo_speech.store.engine import db_unreachable, unreachable_reason
from specivo_speech.store.rows import JobRow
from specivo_speech.workers import conversion_job, edit_job, inference, media_job, transcribe_job
from specivo_speech.workers.steps import HandedOver, LostClaim
from specivo_speech.workers.supervisor import (
    Ending,
    Grace,
    JobThread,
    StopSignal,
    supervise,
)

log = logging.getLogger("daemon.worker")

CONVERSION = pools.CONVERSION
EDIT = pools.EDIT


def _finished(job: JobRow, status: str) -> None:
    metrics.JOBS_FINISHED.labels(metrics.label(job.type), status, metrics.label(job.pool)).inc()


class Outcome:
    """How one claim of a job ended on this worker (the ``outcome`` of its span)."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"  # an attempt failed: retried later, or the job failed
    CANCELLED = "cancelled"
    HANDED_OVER = "handed_over"
    HANDED_BACK = "handed_back"
    LOST = "lost"


_MAX_RECONNECT_DELAY = 30.0


@dataclass
class Worker:
    worker_id: uuid.UUID
    # The model pool (``engines.pool.ModelPool``); None on a media-only worker.
    manager: Any
    blobs: BlobStore
    config: QueueConfig = field(default_factory=QueueConfig)
    waiter: Waiter = field(default_factory=PollingWaiter)
    media_policy: MediaPolicy = field(default_factory=MediaPolicy)
    idle_unload_secs: float = 0
    # Stop the loop after this many seconds with no job (0: never), see ``exit_code``.
    idle_exit_secs: float = 0
    # The exit code of a real idle exit (IDLE_EXIT_CODE); ``idled`` is set only by that exit.
    idle_exit_code: int = 0
    # Monotonic time of the start or of the last job's end: where idleness is counted from.
    last_active: float = field(default_factory=time.monotonic)
    reconnect_delay: float = 2.0
    # A failure that could not be written yet: (job, error).
    unrecorded: tuple[JobRow, BaseException] | None = None
    last_beat: float = 0.0
    # Set by a second stop signal: hand the job back now.
    hurry: threading.Event = field(default_factory=threading.Event)
    # Set once a job was left running at shutdown (the process must exit).
    abandoned: bool = False
    idled: bool = False
    abandoned_thread: JobThread | None = None
    # The tenants served last in the media pool, which yield their turn (``claims.TenantTurns``).
    # None: made from ``config.tenant_turns``.
    turns: claims.TenantTurns | None = None

    def __post_init__(self) -> None:
        if self.turns is None:
            self.turns = claims.TenantTurns(self.config.tenant_turns)

    # -- the loop ------------------------------------------------------------

    def run(self, shutdown: threading.Event) -> None:
        log.info("Worker loop started (worker %s, pools %s)", self.worker_id, ",".join(self.config.pools))
        delay = self.reconnect_delay
        while not shutdown.is_set():
            try:
                self.round(shutdown)
                delay = self.reconnect_delay
            except Exception as exc:
                if db_unreachable(exc):
                    log.warning("%s; retrying in %.0fs", unreachable_reason(exc), delay)
                    shutdown.wait(timeout=delay)
                    delay = min(delay * 2, _MAX_RECONNECT_DELAY)
                else:
                    log.exception("Worker loop error: %s", safe_error(exc))
                    shutdown.wait(timeout=self.config.poll_secs)
        log.info("Shutdown requested; worker loop stops")

    def round(self, shutdown: threading.Event) -> bool:
        """One pass: an overdue failure record, then at most one job. True when a job ran."""
        if self.unrecorded is not None:
            job, error = self.unrecorded
            self.unrecorded = None
            self._record_or_keep(job, error)
        if shutdown.is_set():
            return False
        job = claims.claim(self.worker_id, self.config, held=self._models(), turns=self.turns)
        if job is None:
            self.idle()
            if self._idle_exit_due():
                log.info("No job for %.0f s (IDLE_EXIT_AFTER_SECS); stopping", self.idle_exit_secs)
                self.idled = True
                shutdown.set()
                return False
            self.waiter.wait(self.config.poll_secs, shutdown)
            return False
        self.work_on(job, shutdown)
        self.last_active = time.monotonic()
        return True

    # -- steps ---------------------------------------------------------------

    def idle(self) -> None:
        self._maybe_unload()
        now = time.monotonic()
        if now - self.last_beat >= self.config.heartbeat_secs:
            claims.report_state(self.worker_id, "idle", self._models(), self._installed())
            self._touch_scratch()
            self.last_beat = now

    def _touch_scratch(self) -> None:
        """The scratch directory is alive with its worker (``blob.scratch.touch``)."""
        if self.blobs.scratch_dir is not None:
            scratch.touch(self.blobs.scratch_dir)

    def work_on(self, job: JobRow, shutdown: threading.Event | None = None) -> None:
        started = time.monotonic()
        with logs.bind_job(job.id), tracing.span("job", parent=job.trace_parent, job_id=str(job.id)) as span:
            span.set("job.type", job.type)
            span.set("job.pool", job.pool)
            span.set("tenant.id", str(job.tenant_id))
            span.set("job.attempt", job.attempts + 1)
            with recovery.IN_HAND.working_on(job.id):
                outcome = self._supervised(job, shutdown or threading.Event())
            span.set("outcome", outcome)
        metrics.JOB_SECONDS.labels(metrics.label(job.type), metrics.label(job.pool)).observe(time.monotonic() - started)

    def _supervised(self, job: JobRow, shutdown: threading.Event) -> str:
        """Run the job in its thread under the supervisor; how it ended (``Outcome``)."""
        log.info("Processing job %s (tenant %s, pool %s)", job.id, job.tenant_id, job.pool)
        thread = JobThread(lambda stop: self._process(job, stop), f"job-{job.id}")
        grace = Grace(self.config.shutdown_grace_secs, self.config.finish_grace_secs)
        heartbeat = claims.Heartbeat(
            TenantContext(job.tenant_id), job.id, self.worker_id, self.config, on_beat=self._touch_scratch
        )
        with heartbeat as beat:
            thread.start()
            ending = supervise(thread, beat.stop_reason, shutdown, grace, self.hurry)
        if ending is Ending.ABANDONED:
            self.abandoned, self.abandoned_thread = True, thread
            log.warning("Job %s still running at the end of the shutdown grace period; handing it back", job.id)
            self._hand_back(job)
            return Outcome.HANDED_BACK
        try:
            return self._conclude(job, thread.error, thread.stop)
        finally:
            self._back_to_idle()

    def _process(self, job: JobRow, stop: StopSignal) -> None:
        if job.type == CONVERSION:
            conversion_job.process(job, self.worker_id, self.blobs, self.media_policy, stop)
        elif job.type == EDIT:
            edit_job.process(job, self.worker_id, self.blobs, self.media_policy, stop)
        elif job.pool == pools.MEDIA:
            media_job.process(job, self.worker_id, self.blobs, self.media_policy, stop)
        else:
            transcribe_job.process(job, self.manager, self.worker_id, self.blobs, stop)

    def _conclude(self, job: JobRow, error: BaseException | None, stop: StopSignal) -> str:
        """Record how the job's thread ended; that ending (``Outcome``)."""
        if error is None:
            _finished(job, "succeeded")
            return Outcome.SUCCEEDED
        stopped = self._stopped(job, error, stop)
        if stopped is not None:
            return stopped
        if isinstance(error, MediaRefused):
            # A refused upload is the file's fault, not the service's: no traceback.
            log.info("Job %s refused its input: %s", job.id, safe_error(error))
        else:
            # The stack without the exceptions' messages (they may quote content); the job
            # records a code and a fixed message.
            log.error("Job %s failed: %s\n%s", job.id, type(error).__name__, logs.stack_without_messages(error))
        self._record_or_keep(job, error)
        return Outcome.FAILED

    def _stopped(self, job: JobRow, error: BaseException, stop: StopSignal) -> str | None:
        """The ending of a job that stopped without failing (handed over or back, lost,
        cancelled); None for a failure."""
        if isinstance(error, HandedOver):
            if error.status == "cancelled":
                log.info("Job %s cancelled at its hand-over to pool %s", job.id, error.pool)
                _finished(job, "cancelled")
                return Outcome.CANCELLED
            log.info("Job %s handed over to pool %s", job.id, error.pool)
            return Outcome.HANDED_OVER
        if isinstance(error, LostClaim) or stop.reason == LEASE_LOST:
            log.warning("Job %s is no longer ours (lease lost, handed on or deleted); its result is dropped", job.id)
            return Outcome.LOST
        if not isinstance(error, StageStopped):
            return None
        if stop.reason == CANCELLED:
            self._end_cancelled(job)
            return Outcome.CANCELLED
        self._hand_back(job)
        return Outcome.HANDED_BACK

    def record_failure(self, job: JobRow, error: BaseException) -> None:
        outcome = failures.record_failure(job, error, self.worker_id, self.config)
        if outcome is not None and outcome.status != "queued":
            self._drop_work(job)  # it ended: its checkpoints end with it

    def finish_pending(self) -> None:
        """At exit: one more try to record a failure still pending; else hand the job back
        (if that fails too, its lease runs out and the sweep returns it)."""
        if self.unrecorded is None:
            return
        job, error = self.unrecorded
        self.unrecorded = None
        try:
            self.record_failure(job, error)
            return
        except Exception as exc:
            log.warning("Could not record the failure of job %s at exit: %s", job.id, safe_error(exc))
        self._hand_back(job)

    # -- helpers -------------------------------------------------------------

    def _hand_back(self, job: JobRow) -> None:
        try:
            claims.hand_back(job, self.worker_id)
        except Exception as exc:
            # The lease runs out and the sweep returns the job (one lease loss).
            log.warning("Could not hand job %s back: %s", job.id, safe_error(exc))

    def _end_cancelled(self, job: JobRow) -> None:
        try:
            if not claims.end_cancelled(job, self.worker_id):
                log.warning("Job %s is no longer ours; not marking it cancelled", job.id)
                return
        except Exception as exc:
            # The lease runs out; the sweep ends it ``cancelled`` (cancel_requested is set).
            log.warning("Could not end job %s as cancelled: %s", job.id, safe_error(exc))
            return
        self._drop_work(job)

    def _drop_work(self, job: JobRow) -> None:
        inference.drop_work(self.blobs.for_tenant(TenantContext(job.tenant_id)), job.id)

    def _record_or_keep(self, job: JobRow, error: BaseException) -> None:
        """Record the failure; keep it for later when the database is unreachable; hand
        the job back when recording fails otherwise (it never stays claimed)."""
        try:
            self.record_failure(job, error)
        except Exception as inner:
            if db_unreachable(inner):
                log.warning("%s; recording the failure of job %s later", unreachable_reason(inner), job.id)
                self.unrecorded = (job, error)
                return
            log.exception("Could not record the failure of job %s; handing it back", job.id)
            self._hand_back(job)

    def _back_to_idle(self) -> None:
        if self.manager is not None:
            self.manager.job_done()
        try:
            claims.report_state(self.worker_id, "idle", self._models())
            self.last_beat = time.monotonic()
        except Exception as exc:
            log.warning("Could not reset the worker state: %s", safe_error(exc))

    def _models(self) -> list[str]:
        return self.manager.loaded_ids() if self.manager is not None else []

    def _installed(self) -> list[str] | None:
        """What this worker can load now (an operator may install a model while it runs)."""
        if self.manager is None:
            return None
        try:
            self.manager.warn_left_out()
            return self.manager.loadable()
        except OSError as exc:
            log.warning("Could not list the installed models: %s", safe_error(exc))
            return None

    @property
    def exit_code(self) -> int:
        """The process's exit code after its loop: IDLE_EXIT_CODE after a real idle exit, else 0."""
        return self.idle_exit_code if self.idled else 0

    def _idle_exit_due(self) -> bool:
        return self.idle_exit_secs > 0 and time.monotonic() - self.last_active >= self.idle_exit_secs

    def _maybe_unload(self) -> None:
        """Unload the models not used for ``idle_unload_secs`` (0: never; warm models stay)."""
        if self.manager is None or self.idle_unload_secs <= 0:
            return
        if self.manager.unload_idle(self.idle_unload_secs):
            self.last_beat = 0.0  # report the change with the next beat
