"""The work behind the ``/api/v1/files`` routes, over the jobs schema.

A "file" of these routes is a transcription job with its uploaded input file; its id is
the job's id. Every function takes the caller's tenant: another tenant's job is "not
found", the same as an unknown id. The ``/v1`` API replaces this module.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from sqlalchemy import Connection

from specivo_speech.api.auth import Principal
from specivo_speech.api.schemas import FileResponse, FileUploadResponse, JobError, JobEventResponse
from specivo_speech.api.storage import write_upload
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.registry import model_registry as reg
from specivo_speech.store import blob_keys
from specivo_speech.store.engine import abegin, commit_outcome_unknown
from specivo_speech.store.repos import files, job_events, jobs, tenants, transcripts
from specivo_speech.store.rows import FileRow, JobRow, TranscriptRow

log = logging.getLogger("api.files")


@dataclass(frozen=True)
class UploadForm:
    filename: str
    client_ref: str | None
    language: str | None
    quality: str | None
    no_diarize: bool | None
    model: str | None
    diarize_method: str | None
    recording_datetime: str | None


class InvalidRequest(ValueError):
    """The resolved model, language and diarization cannot run (HTTP 422)."""


class NotFailed(Exception):
    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


def build_request(form: UploadForm, settings: Settings, tenant_language: str | None) -> dict[str, Any]:
    """The job's request, with every default resolved now (the worker reads no settings)."""
    return {
        "language": form.language or tenant_language or "auto",
        "quality": form.quality or "best",
        "model": reg.resolve_model_id(form.model, form.quality, settings.default_model),
        "diarize_method": form.diarize_method,
        "no_diarize": bool(form.no_diarize),
        "retention": {"source": "delete_on_success"},
        "recording_datetime": form.recording_datetime,
    }


def validate_request(request: dict[str, Any], settings: Settings) -> None:
    """Refuse a request the worker could not run: a model that is not enabled, or a
    (model, language, diarization) combination the model does not support."""
    model = request["model"]
    enabled = settings.enabled_model_ids()
    if enabled is not None and model not in enabled:
        raise InvalidRequest(f"model '{model}' is not enabled on this server")
    try:
        reg.validate_combo(model, request["language"], request["diarize_method"])
    except reg.ComboError as exc:
        raise InvalidRequest(str(exc)) from exc


def _submit(
    conn: Connection, principal: Principal, form: UploadForm, settings: Settings, new_file: files.NewFile
) -> JobRow:
    tenant = principal.tenant
    own = tenants.get_own(conn, tenant)
    request = build_request(form, settings, own.default_language if own else None)
    validate_request(request, settings)
    files.create(conn, tenant, new_file)
    file_id = new_file.id
    job = jobs.create(
        conn,
        tenant,
        jobs.NewJob(
            id=new_id(),
            request=request,
            input_file_id=file_id,
            key_id=principal.key_id,
            primary_model_id=request["model"],
            max_attempts=settings.max_file_retries + 1,
            client_ref=form.client_ref,
        ),
    )
    job_events.add(conn, tenant, job.id, "created", {"input_file_id": str(file_id), "bytes": new_file.size})
    return job


async def upload(
    principal: Principal, upload_file: UploadFile, form: UploadForm, settings: Settings
) -> FileUploadResponse:
    """Store the upload (content first, rows second), then queue its transcription.

    Raises ``InvalidRequest`` when the resolved request cannot run.
    """
    tenant = principal.tenant
    file_id = new_id()
    key = blob_keys.file_content(tenant, file_id)
    target = blob_keys.local_path(settings.uploads_dir, key)
    try:
        blob = await write_upload(upload_file, target, settings.max_upload_bytes)
    except BaseException:
        _remove_blob(settings.uploads_dir, key)  # the empty files/<id>/ directory
        raise
    try:
        async with abegin(tenant) as conn:
            job = await conn.run_sync(
                _submit,
                principal,
                form,
                settings,
                files.NewFile(
                    id=file_id,
                    blob_key=key,
                    size=blob.size,
                    sha256=blob.sha256,
                    filename=form.filename,
                    client_ref=form.client_ref,
                ),
            )
    except BaseException as exc:
        if commit_outcome_unknown(exc):
            # The rows may exist: keep the content they would point to.
            log.warning("Upload %s: the connection broke while committing; content kept", file_id)
        else:
            _remove_blob(settings.uploads_dir, key)
        raise
    return FileUploadResponse(
        file_id=job.id,
        input_file_id=file_id,
        status=job.status,
        original_name=form.filename,
        file_size_bytes=blob.size,
        client_ref=job.client_ref,
    )


def _error(error: dict[str, Any] | None) -> JobError | None:
    if not error:
        return None
    return JobError(
        code=str(error.get("code") or "unknown"),
        message=str(error.get("message") or ""),
        retryable=error.get("retryable"),
    )


def _view(job: JobRow, file: FileRow | None) -> FileResponse:
    req = job.request
    transcript_id = (job.result or {}).get("transcript_id")
    return FileResponse(
        id=job.id,
        input_file_id=job.input_file_id,
        status=job.status,
        stage=job.stage,
        original_name=file.filename if file else None,
        file_size_bytes=file.bytes if file else None,
        language=req.get("language"),
        quality=req.get("quality"),
        model=req.get("model"),
        diarize_method=req.get("diarize_method"),
        no_diarize=req.get("no_diarize"),
        client_ref=job.client_ref,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        error=_error(job.error),
        transcript_id=uuid.UUID(transcript_id) if transcript_id else None,
        run_after=job.run_after,
        lease_expires_at=job.lease_expires_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


def _load(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> FileResponse | None:
    job = jobs.get(conn, tenant, job_id)
    if job is None:
        return None
    file = files.get(conn, tenant, job.input_file_id) if job.input_file_id else None
    return _view(job, file)


async def get(tenant: TenantContext, job_id: uuid.UUID) -> FileResponse | None:
    async with abegin(tenant) as conn:
        return await conn.run_sync(_load, tenant, job_id)


def _retry(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> FileResponse | None:
    job = jobs.get(conn, tenant, job_id)
    if job is None:
        return None
    previous = {"attempts": job.attempts, "error_code": (job.error or {}).get("code")}
    if jobs.retry(conn, tenant, job_id) is None:
        raise NotFailed(job.status)
    job_events.add(conn, tenant, job_id, "retried", {"source": "api", **previous})
    return _load(conn, tenant, job_id)


async def retry(tenant: TenantContext, job_id: uuid.UUID) -> FileResponse | None:
    """Put a failed job back in the queue; None when unknown, ``NotFailed`` otherwise."""
    async with abegin(tenant) as conn:
        return await conn.run_sync(_retry, tenant, job_id)


def _transcript(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> tuple[bool, TranscriptRow | None]:
    job = jobs.get(conn, tenant, job_id)
    if job is None:
        return False, None
    transcript_id = (job.result or {}).get("transcript_id")
    if not transcript_id:
        return True, None
    return True, transcripts.get(conn, tenant, uuid.UUID(transcript_id))


async def transcript_path(tenant: TenantContext, job_id: uuid.UUID, settings: Settings) -> tuple[bool, Path | None]:
    """(job exists, path of its transcript file or None when there is none yet)."""
    async with abegin(tenant) as conn:
        found, row = await conn.run_sync(_transcript, tenant, job_id)
    if row is None:
        return found, None
    return True, blob_keys.local_path(settings.transcripts_dir, row.blob_key)


async def events(tenant: TenantContext, job_id: uuid.UUID) -> list[JobEventResponse] | None:
    async with abegin(tenant) as conn:
        job = await conn.run_sync(jobs.get, tenant, job_id)
        if job is None:
            return None
        rows = await conn.run_sync(job_events.list_for_job, tenant, job_id)
    return [JobEventResponse(id=r.id, job_id=r.job_id, at=r.at, kind=r.kind, data=r.data) for r in rows]


def _delete(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> tuple[str | None, str | None] | None:
    job = jobs.get(conn, tenant, job_id)
    if job is None:
        return None
    found, transcript = _transcript(conn, tenant, job_id)
    file = files.get(conn, tenant, job.input_file_id) if job.input_file_id else None
    jobs.delete(conn, tenant, job_id)
    if file is not None:
        files.delete(conn, tenant, file.id)
    return (file.blob_key if file else None), (transcript.blob_key if transcript else None)


async def delete(tenant: TenantContext, job_id: uuid.UUID, settings: Settings) -> bool:
    """Delete the job, its events, transcript and input file; then their blobs."""
    async with abegin(tenant) as conn:
        keys = await conn.run_sync(_delete, tenant, job_id)
    if keys is None:
        return False
    file_key, transcript_key = keys
    if file_key:
        _remove_blob(settings.uploads_dir, file_key)
    if transcript_key:
        _remove_blob(settings.transcripts_dir, transcript_key)
    return True


def _remove_blob(root: str, key: str) -> None:
    """Best effort: the rows are gone already; a blob left behind is only logged."""
    try:
        blob_keys.remove_local(root, key)
    except OSError as exc:
        log.warning("Could not remove blob %s: %s", key, exc)
