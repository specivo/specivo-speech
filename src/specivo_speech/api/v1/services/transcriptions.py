"""``POST /v1/transcriptions``: check the request as it will run, then queue the job.

The job starts in the ``media`` pool, which prepares the recognition audio and hands
it over to the inference pool of its plan; when the file already has recognition audio (an
earlier transcription made it), it starts in that pool.

Every default is filled in here (the tenant's language, the tier) and the planner
(``pipeline.planner``) chooses the model of each stage from what the running workers
have installed and the deployment's routing rules (``ROUTING_RULES``), for each pool of
``INFERENCE_POOLS``, and the best match is the job's pool (``pipeline.pool_choice``). The
request and the plan are stored on the job; the worker runs the plan as it is. Whatever can be
refused is refused now with 422: a language no installed model covers
(``unsupported_language``), a pinned model that is unknown or not installed
(``model_unavailable``), word timings or diarization ``required`` with no model for
them (``alignment_unavailable``, ``diarization_unavailable``). While no job can be planned
for any pool (no inference worker runs), or only a pool whose workers are away could run the
request, the answer is 503 ``not_ready``.

A request that a limit refuses is told so before it is told that it cannot run. So the plan
is made inside the admission, when that first needs the job's pool (``_Planning``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any

from fastapi import Request
from pydantic import TypeAdapter
from sqlalchemy import Connection

from specivo_speech.api.auth import Principal
from specivo_speech.api.blobs import blob_io
from specivo_speech.api.v1.errors import ApiError, ErrorCode, FieldCode, FieldError, invalid_params, retry_later
from specivo_speech.api.v1.idempotency import IdempotentCreate, fingerprint
from specivo_speech.api.v1.schemas.common import RequestModel
from specivo_speech.api.v1.schemas.files import FileName
from specivo_speech.api.v1.schemas.transcriptions import (
    CodeSwitching,
    DiarizationMode,
    SourceRetention,
    TranscriptionOptions,
    TranscriptionRequest,
)
from specivo_speech.api.v1.services import admission, capabilities, forms, remote, reservations, webhooks
from specivo_speech.api.v1.services import retention as retention_service
from specivo_speech.api.v1.services.capabilities import Snapshot
from specivo_speech.api.v1.services.creates import (
    JOB,
    Answer,
    StoredUpload,
    create_from_upload,
    discard_upload,
    idempotent,
    job_created,
    store_upload,
    upload_body_limit,
)
from specivo_speech.api.v1.services.files import FileFields, new_file, readable
from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import pools, quotas, tracing
from specivo_speech.core.audio_header import Header
from specivo_speech.core.ids import new_id
from specivo_speech.core.retention import new_job_expiry, source_expiry
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.pipeline import planner, pool_choice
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
    plan: dict[str, Any]  # the planner's plan (jobs.plan)
    model_id: str
    pool: str  # the inference pool that runs it


def _pins(options: TranscriptionOptions) -> dict[str, str]:
    pins = options.models.model_dump(exclude_none=True) if options.models else {}
    return {stage: str(model_id) for stage, model_id in pins.items()}


def _refused(exc: planner.PlanRefused) -> ApiError:
    return ApiError(422, ErrorCode(exc.code), exc.message, details=exc.details)


def _check_priority(options: TranscriptionOptions, own: TenantRow | None) -> None:
    allowed = quotas.max_priority(own.quotas if own else None)
    if options.priority > allowed:
        message = f"This tenant may ask for a priority of at most {allowed}."
        raise ApiError(422, ErrorCode.PRIORITY_NOT_ALLOWED, message, details={"max_priority": allowed})


def _detects(options: TranscriptionOptions) -> bool:
    """The request asks for detection: candidates, or a language per chunk."""
    return bool(options.language_candidates) or options.code_switching == CodeSwitching.SEGMENTS


def _language(options: TranscriptionOptions, own: TenantRow | None) -> str:
    """The language the request runs in: its own, else ``auto`` when it asks for
    detection, else the tenant's default, else ``auto``. A fixed language with
    detection options is refused."""
    if _detects(options):
        if options.language not in (None, planner.AUTO):
            field = "language_candidates" if options.language_candidates else "code_switching"
            message = f"`{field}` needs detection: leave `language` out or set it to `auto`."
            raise invalid_params(
                [FieldError(location="body", field=field, code=FieldCode.INVALID_VALUE, message=message)]
            )
        return planner.AUTO
    return options.language or (own.default_language if own else None) or planner.AUTO


def plan(options: TranscriptionOptions, settings: Settings, own: TenantRow | None, snap: Snapshot) -> Plan:
    """The job's request and plan with every default resolved, or the 422 (503 while no
    inference worker runs) that refuses it. ``own``: the caller's tenant (its default
    language and quotas); ``snap``: what the running workers have installed."""
    _check_priority(options, own)
    retention_service.check_transcript_days(settings, options.retention.transcript_days if options.retention else None)
    if not snap.pools:
        raise retry_later(503, ErrorCode.NOT_READY, "No inference worker is running; retry later.")
    mode = options.diarization if isinstance(options.diarization, DiarizationMode) else options.diarization.mode
    wanted = planner.Request(
        language=_language(options, own),
        tier=str(options.tier),
        pins=_pins(options),
        word_timings=str(options.word_timings),
        diarization=str(mode),
        candidates=tuple(options.language_candidates or ()),
        code_switching=str(options.code_switching),
    )
    try:
        decided = pool_choice.choose(
            wanted, snap.pools, settings.routing_rules, snap.catalogue.__contains__, away=snap.away
        )
    except pool_choice.PoolAway:
        message = "The workers that have the models this request needs are not running; retry later."
        raise retry_later(503, ErrorCode.NOT_READY, message) from None
    except planner.PlanRefused as exc:
        raise _refused(exc) from None
    retention = options.retention.source if options.retention else SourceRetention.KEEP
    models: dict[str, Any] = {k: v for k, v in (("recognition", decided.recognizer), *_pins(options).items()) if v}
    if decided.recognition.models:
        models["recognition_by_language"] = dict(decided.recognition.models)
    settings_of_job = {
        "language": decided.language,
        "tier": str(options.tier),
        "models": models,
        "word_timings": str(options.word_timings),
        "diarization": {"mode": str(mode)},
        "processing": str(options.processing),
        "retention": {"source": str(retention)},
    }
    if decided.candidates:
        settings_of_job["language_candidates"] = list(decided.candidates)
    if decided.code_switching != "off":
        settings_of_job["code_switching"] = decided.code_switching
    stored = decided.to_json()
    return Plan({"transcription": settings_of_job}, stored, model_id=decided.recognizer, pool=pools.planned(stored))


def _remote_grant(job_plan: Plan, remote_allowed: bool) -> dict[str, Any]:
    """The key's permission for remote engines as it was at submit (``remote.key_allowed``),
    for the worker's check at dispatch (it cannot read keys). Only on jobs the key may send
    out; the tenant's policy and the deployment's switch are checked again when it runs."""
    processing = job_plan.request["transcription"].get("processing")
    return {"remote": {"key_allowed": True}} if remote_allowed and processing != "local" else {}


def _plan_now(
    conn: Connection, tenant: TenantContext, options: TranscriptionOptions, settings: Settings, remote_allowed: bool
) -> Plan:
    """The plan against what runs now, narrowed by the processing policy of this request
    (``remote``: the remote models the tenant, the key or the request do not allow are gone)."""
    own = tenants.get_own(conn, tenant)
    snap = capabilities.snapshot(conn, settings)
    asking = remote.Asking(tenant, settings, own, remote_allowed, str(options.processing))
    snap = remote.for_request(conn, asking, snap, _pins(options))
    return plan(options, settings, own, snap)


def _only_pool(settings: Settings) -> tuple[str, ...]:
    """The inference pool of a job that is not planned (yet): certain only with one pool."""
    names = settings.inference_pool_names()
    return names if len(names) == 1 else ()


class _Planning:
    """The job's plan, made once, when it is first asked for. A refusal is kept for ``result``:
    asked for the pool only, the admission still answers with its own limits first."""

    def __init__(self, make: Callable[[], Plan], settings: Settings) -> None:
        self._make, self._settings = make, settings

    @cached_property
    def _outcome(self) -> Plan | ApiError:
        try:
            return self._make()
        except ApiError as exc:
            return exc

    def inference_pool(self) -> tuple[str, ...]:
        """The job's inference pool; with one pool known without a plan, with several unknown
        for a request that cannot run."""
        only = _only_pool(self._settings)
        if only:
            return only
        outcome = self._outcome
        return (outcome.pool,) if isinstance(outcome, Plan) else ()

    def result(self) -> Plan:
        outcome = self._outcome
        if isinstance(outcome, ApiError):
            raise outcome
        return outcome


@dataclass(frozen=True)
class _Submit:
    """One job to insert, and the key to complete with it."""

    key_id: uuid.UUID
    options: TranscriptionOptions
    settings: Settings
    idem: IdempotentCreate
    request_hash: str
    remote_allowed: bool = False
    header: Header | None = None  # of a file nobody probed yet

    def __call__(self, conn: Connection, tenant: TenantContext, file: FileRow) -> JobRow:
        """``file``: the input's row as the caller read it (locked, or just created)."""
        file_id = file.id
        # The media pool prepares the recognition audio first, unless it exists (a copy
        # made for an earlier job, or the file is recognition audio itself).
        copy = files.recognition_copy(conn, tenant, file_id) if file.role != "recognition" else file
        prepared = copy is not None
        audio_ms = reservations.Input(copy or file, self.header, self.settings).audio_ms
        planning = _Planning(
            lambda: _plan_now(conn, tenant, self.options, self.settings, self.remote_allowed), self.settings
        )
        first = () if prepared else (pools.MEDIA,)
        webhooks.check_job_endpoint(conn, tenant, self.options.webhook_endpoint_id)
        admission.admit(
            conn, tenant, self.settings, pools=lambda: (*first, *planning.inference_pool()), audio_ms=audio_ms
        )
        job_plan = planning.result()
        retention = self.options.retention
        expiry = new_job_expiry(
            retention_service.periods(conn, tenant, self.settings), retention.transcript_days if retention else None
        )
        job = jobs.create(
            conn,
            tenant,
            jobs.NewJob(
                id=new_id(),
                request={**job_plan.request, "expiry": expiry.request, **_remote_grant(job_plan, self.remote_allowed)},
                plan=job_plan.plan,
                input_file_id=file_id,
                retain_secs=expiry.retain_secs,
                key_id=self.key_id,
                pool=job_plan.pool if prepared else pools.MEDIA,
                priority=self.options.priority,
                primary_model_id=job_plan.model_id,
                max_attempts=self.settings.max_file_retries + 1,
                client_ref=self.options.client_ref,
                webhook_endpoint_id=self.options.webhook_endpoint_id,
                metadata=self.options.metadata,
                audio_ms=audio_ms,
                trace_parent=tracing.current_traceparent(),
            ),
        )
        job_events.add(conn, tenant, job.id, "created", {"input_file_id": str(file_id)})
        self.idem.complete(conn, Created(JOB, job.id, 202, self.request_hash))
        return job


# -- JSON: a file uploaded before ----------------------------------------------------


def _for_file(conn: Connection, tenant: TenantContext, body: TranscriptionRequest, submit: _Submit) -> JobRow:
    # FOR SHARE: a delete of the file waits until the job is in (and then refuses).
    admission.lock_tenant(conn, tenant)  # tenant, then file: the order every submit locks in
    file = readable(files.get(conn, tenant, body.file_id, lock="share"))
    return submit(conn, tenant, file)


async def _from_json(request: Request, principal: Principal, store: BlobStore, idem: IdempotentCreate) -> Answer:
    tenant = principal.tenant
    body = await forms.json_body(request, TranscriptionRequest)
    request_hash = fingerprint(OPERATION, body.model_dump(mode="json"))
    options = TranscriptionOptions.model_validate(body.model_dump(exclude={"file_id"}))
    submit = _Submit(principal.key_id, options, idem.settings, idem, request_hash, principal.remote_allowed)

    async def create() -> Answer:
        headed = replace(submit, header=await reservations.peek(store, tenant, body.file_id))
        async with abegin(tenant) as conn:
            job = await conn.run_sync(_for_file, tenant, body, headed)
        return job_created(job)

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
    remote_allowed: bool = False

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
        settings = self.idem.settings
        # The queue and the storage quota, before the body is read; the request's own
        # options before the upload is stored.
        async with abegin(self.tenant) as conn:
            await conn.run_sync(_room_for_one_more, self.tenant, settings)
        filename, options = await self._fields()
        async with abegin(self.tenant) as conn:
            await conn.run_sync(_plan_now, self.tenant, options, settings, self.remote_allowed)
            await conn.run_sync(webhooks.check_job_endpoint, self.tenant, options.webhook_endpoint_id)
        upload = (await self.reader.read()).file
        stored = await store_upload(self.blobs, upload, settings.max_upload_bytes)
        request_hash = self._hash(filename, options, stored.size, stored.sha256)
        header = await reservations.peek_upload(upload.file, stored.size)
        submit = _Submit(self.key_id, options, settings, self.idem, request_hash, self.remote_allowed, header)
        fields = FileFields(filename, None, None)
        try:
            async with abegin(self.tenant) as conn:
                job = await conn.run_sync(_upload_and_submit, self.tenant, stored, fields, submit)
        except BaseException as exc:
            await discard_upload(self.blobs, stored, exc)
            raise
        return job_created(job)


def _room_for_one_more(conn: Connection, tenant: TenantContext, settings: Settings) -> None:
    """Before an upload is received: the queue takes a job, and the tenant has room for a
    byte more (the job is admitted again with its size and its pool once stored)."""
    admission.admit(conn, tenant, settings, pools=(pools.MEDIA, *_only_pool(settings)), audio_ms=None)
    admission.check_storage(conn, tenant, settings, 1)


def _upload_and_submit(
    conn: Connection, tenant: TenantContext, stored: StoredUpload, fields: FileFields, submit: _Submit
) -> JobRow:
    admission.check_storage(conn, tenant, submit.settings, stored.size)
    own = retention_service.periods(conn, tenant, submit.settings)
    file = files.create(conn, tenant, new_file(stored, fields, source_expiry(own, None)))
    return submit(conn, tenant, file)


async def create(request: Request, principal: Principal, store: BlobStore, idem: IdempotentCreate) -> Answer:
    """The principal's key may send audio to remote engines when its ``remote_allowed`` is
    set (its tenant's policy and the deployment's still apply)."""
    tenant, key_id, remote_allowed = principal.tenant, principal.key_id, principal.remote_allowed
    await idem.precheck()
    media = forms.media_type(request)
    if media == forms.JSON:
        return await _from_json(request, principal, store, idem)
    if media != forms.MULTIPART:
        raise forms.unsupported(ACCEPTED)
    reader = forms.FormReader(request, FORM_PARTS, upload_body_limit(idem.settings))
    upload = _Multipart(tenant, key_id, store.for_tenant(tenant), idem, reader, remote_allowed)
    return await create_from_upload(idem, upload)
