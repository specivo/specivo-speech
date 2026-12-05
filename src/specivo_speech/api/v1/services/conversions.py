"""``POST /v1/conversions``: check the request, then queue a conversion job. Added in 0.2.0.

The job runs in the ``media`` pool (``workers.conversion_job``). Everything that can be
refused now is refused with 422: a combination of options the preset does not take
(``core.conversions``), a priority above the tenant's, and, when the file was probed
before (its ``media`` is set), a stream it does not have or a clip that starts after its
end. The request is stored with every default filled in (``request.conversion``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode, FieldCode, FieldError, invalid_params
from specivo_speech.api.v1.idempotency import IdempotentCreate, fingerprint
from specivo_speech.api.v1.render import job_resource
from specivo_speech.api.v1.schemas.conversions import ConversionRequest
from specivo_speech.api.v1.schemas.transcriptions import SourceRetention
from specivo_speech.api.v1.services import admission, forms, webhooks
from specivo_speech.api.v1.services import retention as retention_service
from specivo_speech.api.v1.services.creates import JOB, Answer, idempotent, job_location
from specivo_speech.api.v1.services.files import readable
from specivo_speech.core import conversions, pools, quotas
from specivo_speech.core.ids import new_id
from specivo_speech.core.retention import new_job_expiry
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files, job_events, jobs, tenants
from specivo_speech.store.repos.idempotency import Created
from specivo_speech.store.rows import FileRow, JobRow

OPERATION = "conversions.create"
TYPE = "conversion"
_OPTION_FIELDS = ("preset", "container", "channels", "loudness", "stream", "start_ms", "end_ms")


def field_error(field: str, message: str) -> FieldError:
    return FieldError(location="body", field=field, code=FieldCode.INVALID_VALUE, message=message)


def options_of(body: ConversionRequest) -> conversions.Options:
    """The conversion with its defaults, or 422 naming every field that breaks a rule."""
    try:
        return conversions.parse(body.model_dump(mode="json", include=set(_OPTION_FIELDS)))
    except conversions.InvalidOptions as exc:
        raise invalid_params(field_error(field, message) for field, message in exc.problems) from None


def _check_against_media(file: FileRow, options: conversions.Options) -> None:
    """What the file's probe already tells: the stream exists, the clip starts inside."""
    media: dict[str, Any] = file.media or {}
    streams = media.get("audio_streams")
    problems: list[FieldError] = []
    if isinstance(streams, list) and options.stream >= len(streams):
        problems.append(field_error("stream", f"The file has {len(streams)} audio stream(s), counted from 0."))
    duration = media.get("duration_ms")
    # A video's duration is its header's until a conversion measured it: the worker decides.
    if (
        isinstance(duration, int)
        and not media.get("has_video")
        and options.start_ms is not None
        and options.start_ms >= duration
    ):
        problems.append(field_error("start_ms", f"The recording is {duration} ms long; start before its end."))
    if problems:
        raise invalid_params(problems)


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

    def __call__(self, conn: Connection, tenant: TenantContext) -> JobRow:
        check_priority(conn, tenant, self.body.priority)
        # FOR SHARE: a delete of the file waits until the job is in (and then refuses).
        admission.lock_tenant(conn, tenant)  # tenant, then file: the order every submit locks in
        file = readable(files.get(conn, tenant, self.body.file_id, lock="share"))
        _check_against_media(file, self.options)
        audio_ms = admission.estimated_audio_ms(file, self.idem.settings)
        admission.admit(conn, tenant, self.idem.settings, pools=(pools.MEDIA,), audio_ms=audio_ms)
        admission.check_storage(conn, tenant, self.idem.settings, 1)  # its output adds to the stored files
        retention = self.body.retention.source if self.body.retention else SourceRetention.KEEP
        request = {"conversion": {**self.options.to_json(), "retention": {"source": str(retention)}}}
        expiry = new_job_expiry(retention_service.periods(conn, tenant, self.idem.settings))
        webhooks.check_job_endpoint(conn, tenant, self.body.webhook_endpoint_id)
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
            ),
        )
        job_events.add(conn, tenant, job.id, "created", {"input_file_id": str(file.id)})
        self.idem.complete(conn, Created(JOB, job.id, 202, self.request_hash))
        return job


async def create(request: Request, tenant: TenantContext, key_id: uuid.UUID, idem: IdempotentCreate) -> Answer:
    await idem.precheck()
    if forms.media_type(request) != forms.JSON:
        raise forms.unsupported({forms.JSON})
    body = await forms.json_body(request, ConversionRequest)
    options = options_of(body)
    request_hash = fingerprint(OPERATION, body.model_dump(mode="json"))
    submit = _Submit(key_id, body, options, idem, request_hash)

    async def create_job() -> Answer:
        async with abegin(tenant) as conn:
            job = await conn.run_sync(submit, tenant)
        return Answer(202, job_resource(job), job_location(job.id))

    async def known() -> str:
        return request_hash

    return await idempotent(idem, known_hash=request_hash, fingerprint_body=known, create=create_job)
