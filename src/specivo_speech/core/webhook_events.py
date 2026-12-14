"""Webhook events: their names, what each one carries, and the request body.

The one place these are written down. Every process that writes an event (the API, the
workers, the housekeeper) takes its name and payload from here, and the dispatcher builds
the body here. A request body is small and has no content (no transcript text, no audio,
no links):

    {"type": "job.succeeded", "id": "<event id>", "timestamp": "...", "created_at": "...",
     "data": {"job": <the job as GET /v1/jobs/{id} renders it>}}

It is rendered once, when the event is fanned out, and stored with the delivery: every
attempt and every redelivery sends the same bytes. A job deleted before its event was
fanned out is sent as ``{"id": ..., "status": ...}`` only.

The payload of a job status event (``transcribed``, ``outputs_made``, ``failed``,
``cancelled``) stays in the outbox: its body is the job as it is at fan-out. The ``data`` of
the retention events (added in 0.3.0) is their payload as written: ids, causes and
times only, never a file name, client reference, metadata or text:

- ``file.expiring`` (``expiring``): ``{"file": {"id", "expires_at"}}``,
  ``WEBHOOK_FILE_EXPIRING_HOURS`` before the file's expiry (the housekeeper; a later
  expiry gets a new notice).
- ``file.deleted`` and ``job.deleted`` (``deleted``):
  ``{"file": {"id", "cause", "deleted_at", "receipt_id"}}``; ``cause`` as the deletion receipt's.
- ``transcript.deleted`` (``transcript_deleted``, added in 0.4.0): the same fields and the
  ``job_id`` the transcript belonged to.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from specivo_speech.core.ids import id_time
from specivo_speech.core.timestamps import iso_millis

JOB_SUCCEEDED = "job.succeeded"
JOB_FAILED = "job.failed"
JOB_CANCELLED = "job.cancelled"
JOB_DELETED = "job.deleted"
FILE_EXPIRING = "file.expiring"
FILE_DELETED = "file.deleted"
TRANSCRIPT_DELETED = "transcript.deleted"
PING = "ping"

# The events an endpoint can subscribe to.
SUBSCRIBABLE: tuple[str, ...] = (
    JOB_SUCCEEDED,
    JOB_FAILED,
    JOB_CANCELLED,
    JOB_DELETED,
    FILE_EXPIRING,
    FILE_DELETED,
    TRANSCRIPT_DELETED,
)
# Events whose body is the job as the API renders it (the others send their stored payload).
JOB_STATUS_EVENTS: frozenset[str] = frozenset({JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED})
_STATUS_OF = {JOB_SUCCEEDED: "succeeded", JOB_FAILED: "failed", JOB_CANCELLED: "cancelled"}


# -- what the writers put into the outbox ---------------------------------------------


def transcribed(job_id: uuid.UUID, transcript_id: uuid.UUID) -> dict[str, Any]:
    """``job.succeeded`` of a transcription."""
    return {"job_id": str(job_id), "transcript_id": str(transcript_id)}


def outputs_made(
    job_id: uuid.UUID, output_file_ids: Sequence[str], retimed_transcript_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """``job.succeeded`` of a conversion or an edit; an edit's re-timed transcript too."""
    retimed = {} if retimed_transcript_id is None else {"retimed_transcript_id": str(retimed_transcript_id)}
    return {"job_id": str(job_id), "output_file_ids": list(output_file_ids), **retimed}


def failed(job_id: uuid.UUID, error: Mapping[str, Any]) -> dict[str, Any]:
    """``job.failed``: the code and message of the job's error, nothing else of it."""
    return {"job_id": str(job_id), "error": {"code": error.get("code"), "message": error.get("message")}}


def cancelled(job_id: uuid.UUID) -> dict[str, Any]:
    """``job.cancelled``."""
    return {"job_id": str(job_id)}


def expiring(file_id: uuid.UUID, expires_at: datetime) -> dict[str, Any]:
    """``file.expiring``."""
    return {"file": {"id": str(file_id), "expires_at": iso_millis(expires_at)}}


def deleted(
    event_type: str, subject_id: uuid.UUID, *, cause: str, at: datetime, receipt_id: uuid.UUID | None
) -> dict[str, Any]:
    """``file.deleted`` or ``job.deleted``, under the name of what went (``file``, ``job``)."""
    kind = event_type.partition(".")[0]
    receipt = None if receipt_id is None else str(receipt_id)
    return {kind: {"id": str(subject_id), "cause": cause, "deleted_at": iso_millis(at), "receipt_id": receipt}}


def transcript_deleted(
    transcript_id: uuid.UUID, job_id: uuid.UUID, *, cause: str, at: datetime, receipt_id: uuid.UUID | None
) -> dict[str, Any]:
    """``transcript.deleted``."""
    data = deleted(TRANSCRIPT_DELETED, transcript_id, cause=cause, at=at, receipt_id=receipt_id)
    data["transcript"]["job_id"] = str(job_id)
    return data


# -- the request body -------------------------------------------------------------------


def data_body(event_type: str, event_id: uuid.UUID, data: Mapping[str, Any]) -> str:
    """The body of an event with this ``data`` (the retention events: their payload)."""
    created = iso_millis(id_time(event_id))
    body = {"type": event_type, "id": str(event_id), "timestamp": created, "created_at": created, "data": data}
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def job_body(event_type: str, event_id: uuid.UUID, job_id: uuid.UUID, job: Mapping[str, Any] | None) -> str:
    """The body of a job status event. ``job`` as the API renders it; None: the job is gone,
    only its id and status."""
    rendered = job if job is not None else {"id": str(job_id), "status": _STATUS_OF.get(event_type)}
    return data_body(event_type, event_id, {"job": rendered})


def ping_body(event_id: uuid.UUID, endpoint_id: uuid.UUID) -> str:
    return data_body(PING, event_id, {"endpoint_id": str(endpoint_id)})
