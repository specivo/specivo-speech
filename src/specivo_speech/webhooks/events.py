"""Webhook event types and the request body.

The body is small and has no content (no transcript text, no audio, no links):

    {"type": "job.succeeded", "id": "<event id>", "timestamp": "...", "created_at": "...",
     "data": {"job": <the job as GET /v1/jobs/{id} renders it>}}

It is rendered once, when the event is fanned out, and stored with the delivery: every
attempt and every redelivery sends the same bytes. A job deleted before its event was
fanned out is sent as ``{"id": ..., "status": ...}`` only.

The retention events (added in 0.3.0) carry ids, causes and times only, never a file
name, client reference or metadata; their ``data`` is the outbox row's payload as written:

- ``file.expiring``: ``{"file": {"id", "expires_at"}}``, ``WEBHOOK_FILE_EXPIRING_HOURS``
  before the file's expiry (the housekeeper; a later expiry gets a new notice).
- ``file.deleted``: ``{"file": {"id", "cause", "deleted_at", "receipt_id"}}``, for every
  file a deletion marked (not the internal recognition audio); ``cause`` as the deletion
  receipt's (``expiry`` when it expired). A deletion done by a job (its source retention,
  an edit's ``delete_source``, ``DELETE /v1/jobs/{id}`` of its outputs) goes to that job's
  endpoint, like the job's own events.
- ``job.deleted``: ``{"job": {"id", "cause", "deleted_at", "receipt_id"}}``; ``cause``
  ``api`` (``DELETE /v1/jobs/{id}``) or ``expiry``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from specivo_speech.core.ids import id_time
from specivo_speech.core.timestamps import iso_millis
from specivo_speech.store.rows import JobRow

JOB_SUCCEEDED = "job.succeeded"
JOB_FAILED = "job.failed"
JOB_CANCELLED = "job.cancelled"
JOB_DELETED = "job.deleted"
FILE_EXPIRING = "file.expiring"
FILE_DELETED = "file.deleted"
PING = "ping"

# The events an endpoint can subscribe to.
SUBSCRIBABLE: tuple[str, ...] = (JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED, JOB_DELETED, FILE_EXPIRING, FILE_DELETED)
# Events whose body is the job as the API renders it (the others send their stored payload).
JOB_STATUS_EVENTS: frozenset[str] = frozenset({JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED})
_STATUS_OF = {JOB_SUCCEEDED: "succeeded", JOB_FAILED: "failed", JOB_CANCELLED: "cancelled"}


def _envelope(event_type: str, event_id: uuid.UUID, data: dict[str, Any]) -> str:
    created = iso_millis(id_time(event_id))
    body = {"type": event_type, "id": str(event_id), "timestamp": created, "created_at": created, "data": data}
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def job_body(
    event_type: str,
    event_id: uuid.UUID,
    job_id: uuid.UUID,
    job: JobRow | None,
    transcript_expiries: Mapping[uuid.UUID, datetime] | None = None,
) -> str:
    """The body of a job event; ``job`` None: the job is gone, only its id and status.
    ``transcript_expiries`` as for ``api.v1.render.job_resource``."""
    if job is None:
        rendered: dict[str, Any] = {"id": str(job_id), "status": _STATUS_OF.get(event_type)}
    else:
        from specivo_speech.api.v1.render import job_resource

        rendered = job_resource(job, transcript_expiries).model_dump(mode="json")
    return _envelope(event_type, event_id, {"job": rendered})


def data_body(event_type: str, event_id: uuid.UUID, data: dict[str, Any]) -> str:
    """The body of an event whose ``data`` was written with it (the retention events)."""
    return _envelope(event_type, event_id, data)


def ping_body(event_id: uuid.UUID, endpoint_id: uuid.UUID) -> str:
    return _envelope(PING, event_id, {"endpoint_id": str(endpoint_id)})
