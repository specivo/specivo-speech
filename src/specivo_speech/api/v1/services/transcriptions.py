"""``POST /v1/transcriptions``: check the request as it will run, then queue the job.

The job starts in the ``media`` pool, which prepares the recognition audio and hands
it over to the ``inference`` pool; when the file already has recognition audio (an
earlier transcription made it), it starts in the ``inference`` pool.

Every default is filled in here (the tenant's language, the deployment's default
model) and stored in the job's request; the worker reads no settings. Whatever can be
refused is refused now with 422: a model that is not enabled, a language the model
does not cover, word timings or diarization ``required`` from a model without them.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from pydantic import TypeAdapter
from sqlalchemy import Connection

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.idempotency import IdempotentCreate, fingerprint
from specivo_speech.api.v1.render import job_resource
from specivo_speech.api.v1.schemas.common import RequestModel
from specivo_speech.api.v1.schemas.files import FileName
from specivo_speech.api.v1.schemas.transcriptions import (
    DiarizationMode,
    SourceRetention,
    TranscriptionOptions,
    TranscriptionRequest,
    WordTimings,
)
from specivo_speech.api.v1.services import forms
from specivo_speech.api.v1.services.creates import (
    JOB,
    Answer,
    StoredUpload,
    create_from_upload,
    discard_upload,
    idempotent,
    job_location,
    store_upload,
    upload_body_limit,
)
from specivo_speech.api.v1.services.files import FileFields, new_file, readable
from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import pools, quotas
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.registry import model_registry as reg
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files, job_events, jobs, tenants
from specivo_speech.store.repos.idempotency import Created
from specivo_speech.store.rows import FileRow, JobRow, TenantRow

OPERATION = "transcriptions.create"
FORM_PARTS = ("filename", "options")
OPTIONS = TypeAdapter(TranscriptionOptions)
ACCEPTED = (forms.JSON, forms.MULTIPART)


# -- the request as it runs --------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    request: dict[str, Any]  # the job's request: {"transcription": {...}}
    model_id: str


def _model(options: TranscriptionOptions, language: str, settings: Settings) -> reg.ModelSpec:
    enabled = reg.enabled_models(settings.enabled_model_ids())
    pinned = options.models.recognition if options.models else None
    if pinned is not None:
        spec = next((s for s in enabled if s.id == pinned), None)
        if spec is None:
            raise ApiError(
                422,
                ErrorCode.MODEL_UNAVAILABLE,
                "The pinned model is not enabled here; see GET /v1/models.",
                details={"available": [s.id for s in enabled]},
            )
        return spec
    default_id = settings.default_model or reg.DEFAULT_MODEL_ID
    candidates = sorted(enabled, key=lambda s: s.id != default_id)  # the default first
    for spec in candidates:
        if language == "auto" or spec.languages == ("multi",) or language in spec.languages:
            return spec
    raise _unsupported_language(enabled)


def _unsupported_language(specs: list[reg.ModelSpec]) -> ApiError:
    languages = sorted({lang for s in specs for lang in s.languages})
    return ApiError(
        422,
        ErrorCode.UNSUPPORTED_LANGUAGE,
        "No enabled model covers this language.",
        details={"supported": languages},
    )


def plan(options: TranscriptionOptions, settings: Settings, own: TenantRow | None) -> Plan:
    """The job's request with every default resolved, or the 422 that refuses it.
    ``own``: the caller's tenant (its default language and quotas)."""
    allowed = quotas.max_priority(own.quotas if own else None)
    if options.priority > allowed:
        message = f"This tenant may ask for a priority of at most {allowed}."
        details = {"max_priority": allowed}
        raise ApiError(422, ErrorCode.PRIORITY_NOT_ALLOWED, message, details=details)
    language = options.language or (own.default_language if own else None) or "auto"
    spec = _model(options, language, settings)
    try:
        language = reg.resolve_language(spec, language)
    except reg.ComboError:
        raise _unsupported_language([spec]) from None
    if options.word_timings == WordTimings.REQUIRED and not spec.word_timestamps:
        raise ApiError(422, ErrorCode.ALIGNMENT_UNAVAILABLE, "The model gives no word timings.")
    mode = options.diarization if isinstance(options.diarization, DiarizationMode) else options.diarization.mode
    if mode == DiarizationMode.REQUIRED and "pyannote" not in spec.diarization:
        raise ApiError(422, ErrorCode.DIARIZATION_UNAVAILABLE, "The model cannot tell speakers apart.")
    retention = options.retention.source if options.retention else SourceRetention.KEEP
    settings_of_job = {
        "language": language,
        "models": {"recognition": spec.id},
        "word_timings": str(options.word_timings),
        "diarization": {"mode": str(mode)},
        "retention": {"source": str(retention)},
    }
    return Plan(request={"transcription": settings_of_job}, model_id=spec.id)


@dataclass(frozen=True)
class _Submit:
    """One job to insert, and the key to complete with it."""

    key_id: uuid.UUID
    options: TranscriptionOptions
    settings: Settings
    idem: IdempotentCreate
    request_hash: str

    def __call__(self, conn: Connection, tenant: TenantContext, file: FileRow) -> JobRow:
        """``file``: the input's row as the caller read it (locked, or just created)."""
        own = tenants.get_own(conn, tenant)
        job_plan = plan(self.options, self.settings, own)
        file_id = file.id
        # The media pool prepares the recognition audio first, unless it exists (a copy
        # made for an earlier job, or the file is recognition audio itself).
        prepared = file.role == "recognition" or files.recognition_copy(conn, tenant, file_id) is not None
        job = jobs.create(
            conn,
            tenant,
            jobs.NewJob(
                id=new_id(),
                request=job_plan.request,
                input_file_id=file_id,
                key_id=self.key_id,
                pool=pools.INFERENCE if prepared else pools.MEDIA,
                priority=self.options.priority,
                primary_model_id=job_plan.model_id,
                max_attempts=self.settings.max_file_retries + 1,
                client_ref=self.options.client_ref,
                metadata=self.options.metadata,
            ),
        )
        job_events.add(conn, tenant, job.id, "created", {"input_file_id": str(file_id)})
        self.idem.complete(conn, Created(JOB, job.id, 202, self.request_hash))
        return job


def _answer(job: JobRow) -> Answer:
    return Answer(202, job_resource(job), job_location(job.id))


# -- JSON: a file uploaded before ----------------------------------------------------


def _for_file(conn: Connection, tenant: TenantContext, body: TranscriptionRequest, submit: _Submit) -> JobRow:
    # FOR SHARE: a delete of the file waits until the job is in (and then refuses).
    file = readable(files.get(conn, tenant, body.file_id, lock="share"))
    return submit(conn, tenant, file)


async def _from_json(request: Request, tenant: TenantContext, key_id: uuid.UUID, idem: IdempotentCreate) -> Answer:
    body = await forms.json_body(request, TranscriptionRequest)
    request_hash = fingerprint(OPERATION, body.model_dump(mode="json"))
    options = TranscriptionOptions.model_validate(body.model_dump(exclude={"file_id"}))
    submit = _Submit(key_id, options, idem.settings, idem, request_hash)

    async def create() -> Answer:
        async with abegin(tenant) as conn:
            job = await conn.run_sync(_for_file, tenant, body, submit)
        return _answer(job)

    async def unused() -> str:
        return request_hash

    return await idempotent(idem, known_hash=request_hash, fingerprint_body=unused, create=create)


# -- multipart: upload and transcribe in one call ------------------------------------


class FormFields(RequestModel):
    filename: FileName | None = None
    options: str | None = None


@dataclass
class _Multipart:
    tenant: TenantContext
    key_id: uuid.UUID
    blobs: TenantBlobs
    idem: IdempotentCreate
    reader: forms.FormReader

    async def _fields(self) -> tuple[str | None, TranscriptionOptions]:
        upload = await self.reader.read()
        fields = forms.form_fields(FormFields, upload.texts)
        return fields.filename, forms.json_part(fields.options, OPTIONS, "options") or TranscriptionOptions()

    @staticmethod
    def _hash(filename: str | None, options: TranscriptionOptions, size: int, sha256: str) -> str:
        payload = {"filename": filename, "options": options.model_dump(mode="json"), "bytes": size, "sha256": sha256}
        return fingerprint(OPERATION, payload)

    async def fingerprint_body(self) -> str:
        filename, options = await self._fields()
        size, sha256 = await blob_io(forms.content_digest, (await self.reader.read()).file)
        return self._hash(filename, options, size, sha256)

    async def create(self) -> Answer:
        filename, options = await self._fields()
        settings = self.idem.settings
        # Refuse what cannot run before the upload is stored.
        async with abegin(self.tenant) as conn:
            own = await conn.run_sync(tenants.get_own, self.tenant)
        plan(options, settings, own)
        stored = await store_upload(self.blobs, (await self.reader.read()).file, settings.max_upload_bytes)
        request_hash = self._hash(filename, options, stored.size, stored.sha256)
        submit = _Submit(self.key_id, options, settings, self.idem, request_hash)
        fields = FileFields(filename, None, None)
        try:
            async with abegin(self.tenant) as conn:
                job = await conn.run_sync(_upload_and_submit, self.tenant, stored, fields, submit)
        except BaseException as exc:
            await discard_upload(self.blobs, stored, exc)
            raise
        return _answer(job)


def _upload_and_submit(
    conn: Connection, tenant: TenantContext, stored: StoredUpload, fields: FileFields, submit: _Submit
) -> JobRow:
    file = files.create(conn, tenant, new_file(stored, fields))
    return submit(conn, tenant, file)


async def create(
    request: Request, tenant: TenantContext, key_id: uuid.UUID, store: BlobStore, idem: IdempotentCreate
) -> Answer:
    await idem.precheck()
    media = forms.media_type(request)
    if media == forms.JSON:
        return await _from_json(request, tenant, key_id, idem)
    if media != forms.MULTIPART:
        raise forms.unsupported(ACCEPTED)
    reader = forms.FormReader(request, FORM_PARTS, upload_body_limit(idem.settings))
    return await create_from_upload(idem, _Multipart(tenant, key_id, store.for_tenant(tenant), idem, reader))
