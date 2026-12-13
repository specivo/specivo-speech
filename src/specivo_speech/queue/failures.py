"""Failed jobs: what the client sees, retry or not, and the final ``job.failed`` event.

Permanent errors (unreadable or missing media, a file the media worker refuses with its
own code, an unsupported model combination) fail the job at once. Anything else is
transient: the job goes back to the queue after a backoff with jitter, until
``max_attempts``. A job that fails for good gets a ``job.failed`` outbox event in the
same transaction.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import Connection

from specivo_speech.core import metrics, webhook_events
from specivo_speech.core.errors import ToolKilled
from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.config import QueueConfig
from specivo_speech.stages.errors import STAGE_FAILURES, PermanentStageError, root_cause
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs, outbox
from specivo_speech.store.rows import JobRow

log = logging.getLogger("daemon.failures")

# What a client sees of a failure: a code and a fixed message. The exception's own text
# (paths, library messages, other details of the host) goes only to the server log.
GENERIC_FAILURE = ("transcription_failed", "The transcription failed.")

# A job whose worker died ``max_lease_losses`` times while running it: most likely the
# job itself kills its worker (memory), so it is not offered again.
WORKER_CRASHED = {
    "code": "worker_crashed",
    "message": "The job stopped its worker too many times.",
    "retryable": False,
}


# ``speech_job_failures_total{outcome}`` of a failed attempt queued again (else the job's status).
RETRY = "retry"


def is_retryable(exc: BaseException) -> bool:
    """A database ``DataError`` (a value it refuses) fails the same way on every attempt.
    A failed stage is judged by the error it failed with."""
    cause, _stage = root_cause(exc)
    return not isinstance(cause, _permanent_types())


def _permanent_types() -> tuple[type[BaseException], ...]:
    """The errors that fail a job at once (everything else is retried)."""
    from sqlalchemy.exc import DataError

    from specivo_speech.core.errors import PermanentFileError
    from specivo_speech.pipeline.planner import InvalidPlan
    from specivo_speech.registry.catalogue import UnknownModel

    return (PermanentFileError, UnknownModel, InvalidPlan, DataError)


def _known_failures() -> list[tuple[type[BaseException], str, str]]:
    from specivo_speech.core.errors import (
        HandOverLimit,
        InvalidJobRequest,
        RetimeFailed,
        SourceMissing,
        TranscriptMissing,
        UnsupportedInput,
    )
    from specivo_speech.core.models_dir import ModelNotInstalled
    from specivo_speech.pipeline.planner import InvalidPlan
    from specivo_speech.registry.catalogue import UnknownModel

    return [
        (SourceMissing, "source_missing", "The uploaded media is no longer available."),
        (TranscriptMissing, "transcript_missing", "The transcript to re-time is no longer available."),
        (RetimeFailed, "retime_failed", "The transcript could not be re-timed for the edited file."),
        (HandOverLimit, "handover_limit", "The job moved between workers too often."),
        (UnsupportedInput, "unsupported_input", "The uploaded file could not be read as audio or video."),
        (UnknownModel, "invalid_request", "The job's plan names a model this worker's catalogue does not have."),
        (InvalidPlan, "invalid_request", "The job has no plan this worker can run; submit it again."),
        (InvalidJobRequest, "invalid_request", "The job's request cannot be run; submit it again."),
        (ModelNotInstalled, "model_not_installed", "A model of the job's plan is not installed on the worker."),
    ]


def known_failure_outcomes(pool: str) -> dict[str, tuple[str, ...]]:
    """The codes of the known failures a job of ``pool`` can carry, each with the outcomes
    of ``speech_job_failures_total`` it can have: ``failed`` for a permanent error, also
    ``retry`` for one that is retried (``is_retryable``). A missing model only in the
    pool that loads models."""
    from specivo_speech.core import pools
    from specivo_speech.core.models_dir import ModelNotInstalled

    found: dict[str, tuple[str, ...]] = {}
    for cls, code, _message in _known_failures():
        if pool == pools.MEDIA and issubclass(cls, ModelNotInstalled):
            continue
        outcomes = ("failed",) if issubclass(cls, _permanent_types()) else (RETRY, "failed")
        found[code] = tuple(dict.fromkeys(found.get(code, ()) + outcomes))
    return found


def client_error(exc: BaseException, pool: str | None = None) -> dict[str, object]:
    """The error recorded on a failed job: ``code``, ``message``, ``retryable``, and
    ``stage`` when a stage of the runner failed (classified by the error it failed
    with). An unknown failure in the media pool is ``media_failed``, elsewhere
    ``transcription_failed``."""
    cause, stage = root_cause(exc)
    details = _classify(cause, pool)
    return {**details, "stage": stage} if stage is not None else details


def _classify(exc: BaseException, pool: str | None) -> dict[str, object]:
    from specivo_speech.core import pools
    from specivo_speech.core.errors import MEDIA_FAILED, MediaRefused

    if isinstance(exc, MediaRefused):
        return {"code": exc.code, "message": exc.message, "retryable": False}
    if isinstance(exc, PermanentStageError):
        return {"code": exc.code, "message": STAGE_FAILURES[exc.code], "retryable": False}
    found = [(code, message) for cls, code, message in _known_failures() if isinstance(exc, cls)]
    generic = MEDIA_FAILED if pool == pools.MEDIA else GENERIC_FAILURE
    code, message = found[0] if found else generic
    return {"code": code, "message": message, "retryable": is_retryable(exc)}


def job_failed(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, error: dict[str, Any]) -> None:
    """The outbox event of a job that failed for good; call in the failing transaction."""
    outbox.add(
        conn,
        tenant,
        event_type=webhook_events.JOB_FAILED,
        subject_id=job_id,
        payload=webhook_events.failed(job_id, error),
    )


def job_cancelled(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, via: str) -> None:
    """The event and outbox entry of a job that ended ``cancelled``; call in that transaction.

    ``via`` says which step ended it: ``api`` (it was queued), ``worker`` (stopped at a
    safe point), ``hand_back``, ``retry`` (a retry was due) or ``lease_lost``.
    """
    job_events.add(conn, tenant, job_id, "cancelled", {"via": via})
    payload = webhook_events.cancelled(job_id)
    outbox.add(conn, tenant, event_type=webhook_events.JOB_CANCELLED, subject_id=job_id, payload=payload)


def _count(job: JobRow, status: str, code: str) -> None:
    """``speech_job_failures_total`` (and a retry, or the job's end)."""
    pool, kind = metrics.label(job.pool), metrics.label(job.type)
    outcome = RETRY if status == "queued" else status
    metrics.JOB_FAILURES.labels(kind, pool, metrics.label(code), outcome).inc()
    if status == "queued":
        metrics.RETRIES.labels(pool).inc()
    else:
        metrics.JOBS_FINISHED.labels(kind, status, pool).inc()


def record_failure(
    job: JobRow, exc: BaseException, worker_id: uuid.UUID, config: QueueConfig
) -> jobs.FailureOutcome | None:
    """Record a failed attempt of ``job``; None when the job is no longer ours."""
    tenant = TenantContext(job.tenant_id)
    details = client_error(exc, job.pool)
    failure = jobs.Failure(error=details, retryable=bool(details["retryable"]), backoff=config.backoff_for)
    with begin(tenant) as conn:
        outcome = jobs.record_failure(conn, tenant, job.id, worker_id=worker_id, failure=failure)
        if outcome is None:
            return None
        if outcome.status == "queued":
            data = {"attempts": outcome.attempts, "delay_secs": outcome.delay_secs, "code": details["code"]}
            if "stage" in details:
                data["stage"] = details["stage"]
            if isinstance(exc, ToolKilled):
                data["cause"] = "tool_killed"
            job_events.add(conn, tenant, job.id, "retry_scheduled", data)
        elif outcome.status == "cancelled":
            job_cancelled(conn, tenant, job.id, "retry")
        else:
            job_events.add(conn, tenant, job.id, "failed", {"attempts": outcome.attempts, "code": details["code"]})
            job_failed(conn, tenant, job.id, details)
    _count(job, outcome.status, str(details["code"]))
    if outcome.status == "queued":
        log.warning("Job %s will be retried in %.0fs (attempt %d failed)", job.id, outcome.delay_secs, outcome.attempts)
    elif outcome.status == "cancelled":
        log.info("Job %s failed an attempt and is cancelled (a cancel was requested)", job.id)
    else:
        log.warning("Job %s failed for good after %d attempts (%s)", job.id, outcome.attempts, details["code"])
    return outcome
