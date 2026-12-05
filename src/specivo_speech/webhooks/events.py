"""Webhook event types and the request body.

The body is small and has no content (no transcript text, no audio, no links):

    {"type": "job.succeeded", "id": "<event id>", "timestamp": "...", "created_at": "...",
     "data": {"job": <the job as GET /v1/jobs/{id} renders it>}}

It is rendered once, when the event is fanned out, and stored with the delivery: every
attempt and every redelivery sends the same bytes. A job deleted before its event was
fanned out is sent as ``{"id": ..., "status": ...}`` only.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from specivo_speech.core.ids import id_time
from specivo_speech.store.rows import JobRow

JOB_SUCCEEDED = "job.succeeded"
JOB_FAILED = "job.failed"
JOB_CANCELLED = "job.cancelled"
PING = "ping"

# The events an endpoint can subscribe to.
SUBSCRIBABLE: tuple[str, ...] = (JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED)
_STATUS_OF = {JOB_SUCCEEDED: "succeeded", JOB_FAILED: "failed", JOB_CANCELLED: "cancelled"}


def _timestamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _envelope(event_type: str, event_id: uuid.UUID, data: dict[str, Any]) -> str:
    created = _timestamp(id_time(event_id))
    body = {"type": event_type, "id": str(event_id), "timestamp": created, "created_at": created, "data": data}
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def job_body(event_type: str, event_id: uuid.UUID, job_id: uuid.UUID, job: JobRow | None) -> str:
    """The body of a job event; ``job`` None: the job is gone, only its id and status."""
    if job is None:
        rendered: dict[str, Any] = {"id": str(job_id), "status": _STATUS_OF.get(event_type)}
    else:
        from specivo_speech.api.v1.render import job_resource

        rendered = job_resource(job).model_dump(mode="json")
    return _envelope(event_type, event_id, {"job": rendered})


def ping_body(event_id: uuid.UUID, endpoint_id: uuid.UUID) -> str:
    return _envelope(PING, event_id, {"endpoint_id": str(endpoint_id)})
