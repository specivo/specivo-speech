"""Stored rows as ``/v1`` resources. Pure functions: no database, no I/O."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from specivo_speech.api.v1.schemas.files import FileResource, FileStatus, MediaInfo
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
from specivo_speech.store.rows import FileRow, JobEventRow, JobRow

log = logging.getLogger("api.render")


def file_resource(row: FileRow) -> FileResource:
    return FileResource(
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


def job_resource(row: JobRow) -> JobResource:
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
        result=_result(row),
        error=_error(row.error) if row.status == "failed" else None,
        warnings=[JobWarning.model_validate(w) for w in row.warnings or []],
        client_ref=row.client_ref,
        metadata=row.metadata,
    )


def _result(row: JobRow) -> JobResult | None:
    if row.status != "succeeded" or not row.result:
        return None
    return JobResult(transcript_id=row.result.get("transcript_id"))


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
