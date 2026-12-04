"""Job leases, heartbeats, expired-lease recovery and retry scheduling.

A worker takes a job with ``jobs.claim_next``: the job turns ``running`` with the
worker's id in ``claimed_by`` and a lease of ``STALE_CLAIM_SECS``. While it works, a
heartbeat thread extends the lease every ``CLAIM_HEARTBEAT_SECS``. A worker that dies
stops extending it; once the lease runs out the sweep (every worker runs it) puts the
job back in the queue, or fails it on its last attempt. A restarted worker has a new
id, so its earlier jobs come back after at most one lease.

A failed attempt counts in ``attempts``; a retry waits ``RETRY_BACKOFF_SECS *
2**(earlier attempts)``, capped at ``RETRY_BACKOFF_MAX_SECS``.
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass

from specivo_speech.core.settings import load_daemon_settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import jobs, workers

log = logging.getLogger("daemon.claims")


@dataclass(frozen=True)
class RecoveryConfig:
    heartbeat_secs: float = 30
    # The lease: how long a job stays claimed without a heartbeat.
    stale_secs: float = 300
    backoff_secs: int = 60
    backoff_max_secs: int = 3600
    sweep_every_secs: float = 60

    @classmethod
    def from_env(cls) -> RecoveryConfig:
        s = load_daemon_settings()
        return cls(
            heartbeat_secs=s.claim_heartbeat_secs,
            stale_secs=s.stale_claim_secs,
            backoff_secs=s.retry_backoff_secs,
            backoff_max_secs=s.retry_backoff_max_secs,
        )

    def backoff_for(self, earlier_failures: int) -> int:
        """Seconds to wait before the attempt after ``earlier_failures`` failed ones."""
        return min(self.backoff_max_secs, self.backoff_secs * (2 ** max(0, earlier_failures)))


class Heartbeat:
    """Extend one claimed job's lease (and the worker's heartbeat) from a background thread.

    Each beat is its own short transaction on the shared engine. Errors are logged and
    retried on the next beat; they never reach the worker. ``lost`` turns true when the
    job is no longer ours (the lease ran out and the sweep handed it on).
    """

    def __init__(self, tenant: TenantContext, job_id: uuid.UUID, worker_id: uuid.UUID, config: RecoveryConfig) -> None:
        self._tenant = tenant
        self._job_id = job_id
        self._worker_id = worker_id
        self._config = config
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{str(job_id)[:8]}", daemon=True)
        self.beats = 0
        self.lost = False

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.wait(self._config.heartbeat_secs):
            self.beat()

    def beat(self) -> None:
        try:
            with begin(self._tenant) as conn:
                ours = jobs.extend_lease(
                    conn, self._tenant, self._job_id, worker_id=self._worker_id, lease_secs=self._config.stale_secs
                )
                workers.heartbeat(conn, self._worker_id)
            self.beats += 1
            if not ours and not self.lost:
                self.lost = True
                log.warning("Job %s is no longer ours (its lease ran out and it was handed on)", self._job_id)
        except Exception as exc:
            log.warning("Heartbeat for job %s failed: %s", self._job_id, exc)


def is_retryable(exc: BaseException) -> bool:
    from specivo_speech.core.errors import PermanentFileError
    from specivo_speech.registry import model_registry as reg

    return not isinstance(exc, (PermanentFileError, reg.ComboError))


# What a client sees of a failure: a code and a fixed message. The exception's own text
# (paths, library messages, other details of the host) goes only to the server log.
GENERIC_FAILURE = ("transcription_failed", "The transcription failed.")


def _known_failures() -> list[tuple[type[BaseException], str, str]]:
    from specivo_speech.core.errors import SourceMissing, UnsupportedInput
    from specivo_speech.registry import model_registry as reg

    return [
        (SourceMissing, "source_missing", "The uploaded media is no longer available."),
        (UnsupportedInput, "unsupported_input", "The uploaded file could not be read as audio or video."),
        (reg.ComboError, "invalid_request", "The requested model, language or diarization is not supported."),
    ]


def client_error(exc: BaseException) -> dict[str, object]:
    """The error recorded on a failed job: ``code``, ``message`` and ``retryable``."""
    found = [(code, message) for cls, code, message in _known_failures() if isinstance(exc, cls)]
    code, message = found[0] if found else GENERIC_FAILURE
    return {"code": code, "message": message, "retryable": is_retryable(exc)}
