"""Stored rows as ``/v1`` resources. Pure functions: no database, no I/O."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from specivo_speech.api.v1.schemas.files import (
    FetchError,
    FetchStatus,
    FileFetch,
    FileResource,
    FileStatus,
    MediaInfo,
)
from specivo_speech.api.v1.schemas.jobs import (
    JobError,
    JobEvent,
    JobRequest,
    JobResource,
    JobResult,
    JobStage,
    JobStatus,
    JobWarning,
)
from specivo_speech.api.v1.schemas.webhooks import WebhookDelivery, WebhookEndpoint
from specivo_speech.store.repos.url_fetches import FetchState
from specivo_speech.store.rows import FileRow, JobEventRow, JobRow, WebhookDeliveryRow, WebhookEndpointRow

log = logging.getLogger("api.render")


# Messages of a fetch's error codes: fixed, never with the URL.
FETCH_MESSAGES = {
    "url_not_allowed": "A redirect led off this tenant's allow-list, or changed the scheme.",
    "address_not_allowed": "The URL's host resolves to an address this deployment does not call.",
    "unresolvable": "The URL's host could not be resolved.",
    "too_many_redirects": "The URL redirected more than 3 times.",
    "http_status": "The server did not answer 200.",
    "bad_response": "The server's answer could not be used (an encoded body, a bad length or redirect).",
    "too_large": "The body is larger than this deployment fetches.",
    "quota_exceeded": "The file would pass this tenant's storage quota.",
    "timeout": "The server did not answer in time.",
    "connection_failed": "The connection to the server failed.",
    "tls_failed": "The TLS handshake failed.",
    "invalid_url": "The URL is not valid.",
    "scheme_not_allowed": "Only https URLs are fetched.",
    "secret_unavailable": "The stored URL cannot be opened (SPEECH_SECRET_KEY changed).",
    "file_gone": "The file was deleted before it was fetched.",
    "expired": "The fetch did not end in time (URL_FETCH_MAX_AGE_SECS) and was given up.",
    "interrupted": "The last attempt was cut off inside the service and none was left.",
    "internal_error": "The fetch failed inside the service.",
}


def file_fetch(state: FetchState | None) -> FileFetch | None:
    if state is None:
        return None
    error = None
    if state.last_error is not None:
        message = FETCH_MESSAGES.get(state.last_error, "The fetch failed.")
        error = FetchError(code=state.last_error, message=message, http_status=state.last_status_code)
    return FileFetch(status=FetchStatus(state.status), host=state.host, attempts=state.attempts, error=error)


def file_resource(row: FileRow, fetch: FetchState | None = None) -> FileResource:
    return FileResource(
        fetch=file_fetch(fetch),
        id=row.id,
        status=FileStatus(row.status),
        role=row.role,
        bytes=row.bytes,
        sha256=row.sha256,
        filename=row.filename,
        client_ref=row.client_ref,
        metadata=row.metadata,
        created_at=row.created_at,
        expires_at=row.expires_at,
        deleted_at=row.deleted_at,
        notify_before_expiry=row.notify_before_expiry,
        derived_from=row.derived_from_id,
        media=MediaInfo.model_validate(row.media) if row.media else None,
    )


def _stages(stored: list[dict[str, Any]] | None) -> list[JobStage]:
    """The job's stage records; a record that does not read as a stage is left out (and
    logged) rather than failing the whole response."""
    shown = []
    for record in stored or []:
        try:
            shown.append(JobStage.model_validate(record))
        except ValidationError:
            log.warning("A stage record of a job could not be shown and is left out")
    return shown


def _transcript_id(row: JobRow) -> uuid.UUID | None:
    """The transcript a succeeded job made: a transcription's, or the one an edit re-timed
    (added in 0.4.0)."""
    result = row.result if row.status == "succeeded" else None
    stored = (result or {}).get("retimed_transcript_id" if row.type == "edit" else "transcript_id")
    return uuid.UUID(str(stored)) if stored else None


def transcript_ids(rows: Iterable[JobRow]) -> list[uuid.UUID]:
    """The transcripts these jobs made (``_transcript_id``), for the lookup of their expiry
    (``store.repos.transcripts.expiries``) that ``job_resource`` shows, and for deleting a
    job with its transcript."""
    return [found for found in map(_transcript_id, rows) if found is not None]


def job_resource(row: JobRow, transcript_expiries: Mapping[uuid.UUID, datetime] | None = None) -> JobResource:
    """``transcript_expiries``: when the live transcripts of ``transcript_ids`` expire; one
    missing there shows ``result.transcript_expires_at`` null (kept until deleted, or gone)."""
    return JobResource(
        id=row.id,
        type=row.type,
        status=JobStatus(row.status),
        stage=row.stage,
        progress=row.progress,
        stages=_stages(row.stages),
        priority=row.priority,
        request=JobRequest.model_validate(row.request),
        plan=row.plan,
        input_file_id=row.input_file_id,
        attempt=row.attempts,
        max_attempts=row.max_attempts,
        cancel_requested=row.cancel_requested,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        expires_at=row.expires_at,
        result=_result(row, transcript_expiries or {}),
        error=_error(row.error) if row.status == "failed" else None,
        warnings=[JobWarning.model_validate(w) for w in row.warnings or []],
        client_ref=row.client_ref,
        metadata=row.metadata,
        webhook_endpoint_id=row.webhook_endpoint_id,
    )


def _result(row: JobRow, transcript_expiries: Mapping[uuid.UUID, datetime]) -> JobResult | None:
    if row.status != "succeeded" or not row.result:
        return None
    result = row.result
    made = _transcript_id(row)
    expires = transcript_expiries.get(made) if made else None
    keys = _RESULT_KEYS.get(row.type)
    if keys is None:
        return JobResult(transcript_id=made, transcript_expires_at=expires, remote_usage=result.get("remote_usage"))
    return JobResult.model_validate({**{k: result.get(k) for k in keys}, "transcript_expires_at": expires})


_MEDIA_RESULT = ("output_file_ids", "outputs", "time_map")
_RESULT_KEYS = {
    "conversion": _MEDIA_RESULT,
    "edit": (*_MEDIA_RESULT, "applied", "verification", "source_deleted", "deletion_receipt", "retimed_transcript_id"),
}


def _error(error: dict[str, Any] | None) -> JobError:
    error = error or {}
    return JobError(
        code=str(error.get("code") or "transcription_failed"),
        message=str(error.get("message") or "The job failed."),
        stage=error.get("stage"),
        retryable=bool(error.get("retryable")),
    )


def job_event(row: JobEventRow) -> JobEvent:
    return JobEvent(id=row.id, at=row.at, kind=row.kind, data=row.data)


def webhook_endpoint(row: WebhookEndpointRow) -> WebhookEndpoint:
    """Never the secret (sealed or not)."""
    return WebhookEndpoint(
        id=row.id,
        url=row.url,
        description=row.description,
        events=list(row.events or []),
        enabled=row.enabled,
        disabled_reason=row.disabled_reason,
        previous_secret_expires_at=row.previous_secret_expires_at,
        failing_since=row.failing_since,
        default=row.is_default,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def webhook_delivery(row: WebhookDeliveryRow) -> WebhookDelivery:
    return WebhookDelivery(
        id=row.id,
        endpoint_id=row.endpoint_id,
        event_id=row.event_id,
        event_type=row.event_type,
        job_id=row.subject_id if row.event_type.startswith("job.") else None,
        file_id=row.subject_id if row.event_type.startswith("file.") else None,
        transcript_id=row.subject_id if row.event_type.startswith("transcript.") else None,
        status=row.status,
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at if row.status == "pending" else None,
        last_attempt_at=row.last_attempt_at,
        last_status_code=row.last_status_code,
        last_error=row.last_error,
        last_response=row.last_response,
        delivered_at=row.delivered_at,
        redelivery_of=row.redelivery_of,
        created_at=row.created_at,
    )
