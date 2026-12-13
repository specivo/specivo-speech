"""``POST /v1/conversions``: check the request, then queue a conversion job. Added in 0.2.0.

The job runs in the ``media`` pool (``workers.conversion_job``). Everything that can be
refused now is refused with 422: a combination of options the preset or the custom ``format``
does not take (``core.conversions``), a priority above the tenant's, a preset or format whose encoder or
muxer the media workers' ffmpeg lacks (``preset_unavailable``, added in 0.3.0), and, when the file was
probed before (its ``media`` is set), a stream it does not have or a clip that starts
after its end. The request is stored with every default filled in (``request.conversion``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace

from fastapi import Request
from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode, FieldCode, FieldError, invalid_params
from specivo_speech.api.v1.idempotency import IdempotentCreate, fingerprint
from specivo_speech.api.v1.schemas.conversions import ConversionRequest
from specivo_speech.api.v1.schemas.transcriptions import SourceRetention
from specivo_speech.api.v1.services import admission, capabilities, forms, reservations, webhooks
from specivo_speech.api.v1.services import retention as retention_service
from specivo_speech.api.v1.services.creates import JOB, Answer, idempotent, job_created
from specivo_speech.api.v1.services.files import readable
from specivo_speech.blob.base import BlobStore
from specivo_speech.core import conversions, output_sizes, pools, quotas, tracing
from specivo_speech.core.audio_header import Header
from specivo_speech.core.ids import new_id
from specivo_speech.core.output_formats import CUSTOM
from specivo_speech.core.retention import new_job_expiry
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files, job_events, jobs, tenants
from specivo_speech.store.repos.idempotency import Created
from specivo_speech.store.rows import FileRow, JobRow

OPERATION = "conversions.create"
TYPE = "conversion"
_OPTION_FIELDS = ("preset", "format", "container", "channels", "loudness", "stream", "start_ms", "end_ms")


def field_error(field: str, message: str) -> FieldError:
    return FieldError(location="body", field=field, code=FieldCode.INVALID_VALUE, message=message)


def options_of(body: ConversionRequest) -> conversions.Options:
    """The conversion with its defaults, or 422 naming every field that breaks a rule."""
    try:
        return conversions.parse(body.model_dump(mode="json", include=set(_OPTION_FIELDS)))
    except conversions.InvalidOptions as exc:
        fields = [field_error(field, message) for field, message in exc.problems]
        if not {"preset", "format"} & body.model_fields_set:
            fields = [f.model_copy(update={"code": FieldCode.MISSING}) if f.field == "preset" else f for f in fields]
        raise invalid_params(fields) from None


def check_against_media(file: FileRow, stream: int, start_ms: int | None = None) -> None:
    """What the file's probe already tells (the media worker checks the same against its
    own probe: ``core.conversions.source_problems``): the stream exists, a clip starts
    inside an audio-only recording of exact length."""
    known = conversions.KnownMedia.of_json(file.media)
    problems = conversions.source_problems(known, stream, start_ms)
    if problems:
        raise invalid_params(field_error(p.field, p.message) for p in problems)


def check_writable(conn: Connection, chosen: conversions.Options) -> None:
    """422 ``preset_unavailable`` when a live media worker's ffmpeg lacks the encoder or the
    muxer of the preset or the custom format (``media.encoders``), or a live worker of an older
    release does not know custom formats; what nobody checked yet is accepted."""
    if capabilities.writable(conn, chosen) != conversions.Availability.UNAVAILABLE:
        return
    fmt = chosen.format
    if fmt is not None:
        message = (
            f"This deployment cannot write `{fmt.codec}` as `{fmt.container}`: a media worker's ffmpeg lacks the "
            "encoder or the container format, or the worker is of an older release."
        )
        details = {"preset": CUSTOM, "codec": str(fmt.codec), "container": str(fmt.container)}
        raise ApiError(422, ErrorCode.PRESET_UNAVAILABLE, message, details=details)
    what = f"`{chosen.preset}` preset" + (f" as `{chosen.container}`" if chosen.container else "")
    message = f"This deployment cannot write the {what}: its ffmpeg lacks the encoder or the container format."
    raise ApiError(422, ErrorCode.PRESET_UNAVAILABLE, message, details={"preset": str(chosen.preset)})


def check_priority(conn: Connection, tenant: TenantContext, priority: int) -> None:
    own = tenants.get_own(conn, tenant)
    allowed = quotas.max_priority(own.quotas if own else None)
    if priority > allowed:
        message = f"This tenant may ask for a priority of at most {allowed}."
        raise ApiError(422, ErrorCode.PRIORITY_NOT_ALLOWED, message, details={"max_priority": allowed})


@dataclass(frozen=True)
class _Submit:
    key_id: uuid.UUID
    body: ConversionRequest
    options: conversions.Options
    idem: IdempotentCreate
    request_hash: str
    header: Header | None = None  # of a file nobody probed yet

    def __call__(self, conn: Connection, tenant: TenantContext) -> JobRow:
        check_priority(conn, tenant, self.body.priority)
        # FOR SHARE: a delete of the file waits until the job is in (and then refuses).
        admission.lock_tenant(conn, tenant)  # tenant, then file: the order every submit locks in
        file = readable(files.get(conn, tenant, self.body.file_id, lock="share"))
        check_against_media(file, self.options.stream, self.options.start_ms)
        check_writable(conn, self.options)
        webhooks.check_job_endpoint(conn, tenant, self.body.webhook_endpoint_id)
        given = reservations.Input(file, self.header, self.idem.settings)
        audio_ms = given.audio_ms
        admission.admit(conn, tenant, self.idem.settings, pools=(pools.MEDIA,), audio_ms=audio_ms)
        estimate = output_sizes.conversion(self.options, given.source)
        reserved = admission.reserve_output(conn, tenant, self.idem.settings, estimate)
        retention = self.body.retention.source if self.body.retention else SourceRetention.KEEP
        request = {"conversion": {**self.options.to_json(), "retention": {"source": str(retention)}}}
        expiry = new_job_expiry(retention_service.periods(conn, tenant, self.idem.settings))
        job = jobs.create(
            conn,
            tenant,
            jobs.NewJob(
                id=new_id(),
                type=TYPE,
                request={**request, "expiry": expiry.request},
                retain_secs=expiry.retain_secs,
                input_file_id=file.id,
                key_id=self.key_id,
                pool=pools.MEDIA,
                priority=self.body.priority,
                max_attempts=self.idem.settings.max_file_retries + 1,
                client_ref=self.body.client_ref,
                webhook_endpoint_id=self.body.webhook_endpoint_id,
                metadata=self.body.metadata,
                audio_ms=audio_ms,
                reserved_bytes=reserved,
                trace_parent=tracing.current_traceparent(),
            ),
        )
        job_events.add(conn, tenant, job.id, "created", {"input_file_id": str(file.id)})
        self.idem.complete(conn, Created(JOB, job.id, 202, self.request_hash))
        return job


async def create(
    request: Request, tenant: TenantContext, key_id: uuid.UUID, idem: IdempotentCreate, store: BlobStore
) -> Answer:
    await idem.precheck()
    if forms.media_type(request) != forms.JSON:
        raise forms.unsupported({forms.JSON})
    body = await forms.json_body(request, ConversionRequest)
    options = options_of(body)
    # Without a ``format`` (added in 0.4.0) as before it existed: a key used then still matches.
    unset = {"format"} if body.format is None else None
    request_hash = fingerprint(OPERATION, body.model_dump(mode="json", exclude=unset))
    submit = _Submit(key_id, body, options, idem, request_hash)

    async def create_job() -> Answer:
        ready = replace(submit, header=await reservations.peek(store, tenant, body.file_id))
        async with abegin(tenant) as conn:
            job = await conn.run_sync(ready, tenant)
        return job_created(job)

    async def known() -> str:
        return request_hash

    return await idempotent(idem, known_hash=request_hash, fingerprint_body=known, create=create_job)
