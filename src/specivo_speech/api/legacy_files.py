"""The work behind the ``/api/v1/files`` routes, over the jobs schema.

A "file" of these routes is a transcription job with its uploaded input file; its id is
the job's id. Every function takes the caller's tenant: another tenant's job is "not
found", the same as an unknown id. The ``/v1`` API replaces this module.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, BinaryIO

from fastapi import UploadFile
from sqlalchemy import Connection

from specivo_speech.api.auth import Principal
from specivo_speech.api.blobs import blob_io
from specivo_speech.api.schemas import FileResponse, FileUploadResponse, JobError, JobEventResponse
from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, BlobStore, TenantBlobs
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.registry import model_registry as reg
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


class NoTranscriptYet(Exception):
    """The job has no transcript (yet)."""


class TranscriptMissing(Exception):
    """The transcript's row exists, its blob does not."""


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
    principal: Principal, upload_file: UploadFile, form: UploadForm, settings: Settings, store: BlobStore
) -> FileUploadResponse:
    """Store the upload (content first, rows second), then queue its transcription.

    The content streams into the blob store in a blob I/O thread, with its size limit
    (``blob.base.TooLarge``, 413) and checksum; the store leaves nothing behind on an
    error. Raises ``InvalidRequest`` when the resolved request cannot run.
    """
    tenant = principal.tenant
    blobs = store.for_tenant(tenant)
    file_id = new_id()
    key = blob_keys.file_content(tenant, file_id)
    # Starlette spooled the upload (memory, then a temporary file) and rewound it.
    blob = await blob_io(blobs.put, key, upload_file.file, max_bytes=settings.max_upload_bytes)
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
            await blob_io(_remove_blob, blobs, key)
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


@dataclass(frozen=True)
class TranscriptBody:
    """A transcript ready to send: ``stream`` (the stored JSON as it is; close it) or
    ``content`` (rendered)."""

    media_type: str
    extension: str
    content: bytes = b""
    stream: BinaryIO | None = None
    size: int | None = None  # of the stream, when the store knows it


_JSON = "application/json"


async def transcript(
    tenant: TenantContext, job_id: uuid.UUID, store: BlobStore, fmt: str, words: bool
) -> TranscriptBody | None:
    """The job's transcript as JSON (``words=False`` drops word timings) or Markdown.

    None when the job is unknown; ``NoTranscriptYet`` or ``TranscriptMissing`` otherwise.
    Reading, parsing and rendering run in a blob I/O thread.
    """
    async with abegin(tenant) as conn:
        found, row = await conn.run_sync(_transcript, tenant, job_id)
    if not found:
        return None
    if row is None:
        raise NoTranscriptYet
    blobs = store.for_tenant(tenant)
    try:
        if fmt == "json" and words:
            return await blob_io(_open, blobs, row.blob_key)
        return await blob_io(_render, blobs, row.blob_key, fmt, words)
    except BlobNotFound as exc:
        raise TranscriptMissing from exc


def _open(blobs: TenantBlobs, key: str) -> TranscriptBody:
    info = blobs.stat(key)
    if info is None:
        raise BlobNotFound(key)
    return TranscriptBody(_JSON, "json", stream=blobs.open(key), size=info.size)


def _render(blobs: TenantBlobs, key: str, fmt: str, words: bool) -> TranscriptBody:
    from specivo_speech.transcript.builder import json_to_markdown, without_words

    document = json.loads(blobs.read_bytes(key))
    if fmt == "md":
        return TranscriptBody("text/markdown; charset=utf-8", "md", json_to_markdown(document).encode("utf-8"))
    return TranscriptBody(_JSON, "json", json.dumps(without_words(document), ensure_ascii=False).encode("utf-8"))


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


async def delete(tenant: TenantContext, job_id: uuid.UUID, store: BlobStore) -> bool:
    """Delete the job, its events, transcript and input file; then their blobs."""
    async with abegin(tenant) as conn:
        keys = await conn.run_sync(_delete, tenant, job_id)
    if keys is None:
        return False
    blobs = store.for_tenant(tenant)
    for key in keys:
        if key:
            await blob_io(_remove_blob, blobs, key)
    return True


def _remove_blob(blobs: TenantBlobs, key: str) -> None:
    """Best effort: the rows are gone already; a blob left behind is logged, and the
    blob sweep removes it later."""
    try:
        blobs.delete(key)
    except Exception as exc:
        log.warning("Could not remove a blob of tenant %s: %s", blobs.tenant.tenant_id, str(exc).strip()[:200])
