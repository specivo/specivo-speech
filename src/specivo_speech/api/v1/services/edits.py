"""``POST /v1/edits``: check the request, then queue an edit job. Added in 0.2.0.

The job runs in the ``media`` pool (``workers.edit_job``). Everything that can be
refused now is refused with 422: a field out of its rules (``invalid_params``), ranges
of different actions that overlap, and, when the file was probed before (its ``media``
is set), a stream it does not have, a range that starts at or after the end of an
audio-only recording, or a range too short to verify in the output's codec
(``invalid_ranges``), and an output preset or custom format whose encoder or muxer the media workers'
ffmpeg lacks (``preset_unavailable``, added in 0.3.0; also ``channels: split`` while a worker
that does not know it runs). ``retime_transcript_id`` (added in
0.4.0) is checked by ``edit_retime``. The request is stored with every
default filled in (``request.edit``).
"""

from __future__ import annotations

import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

from fastapi import Request
from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode, FieldError, invalid_params
from specivo_speech.api.v1.idempotency import IdempotentCreate, fingerprint
from specivo_speech.api.v1.schemas.edits import EditOutput, EditRequest
from specivo_speech.api.v1.services import (
    admission,
    capabilities,
    edit_retime,
    edit_segments,
    forms,
    reservations,
    retention,
    webhooks,
)
from specivo_speech.api.v1.services.conversions import check_against_media, check_priority, check_writable, field_error
from specivo_speech.api.v1.services.creates import JOB, Answer, idempotent, job_created
from specivo_speech.api.v1.services.files import readable
from specivo_speech.blob.base import BlobStore
from specivo_speech.core import conversions, edits, output_sizes, pools, tracing
from specivo_speech.core.audio_header import Header
from specivo_speech.core.ids import new_id
from specivo_speech.core.output_formats import CUSTOM
from specivo_speech.core.retention import new_job_expiry
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files, job_events, jobs
from specivo_speech.store.repos.idempotency import Created
from specivo_speech.store.rows import FileRow, JobRow

OPERATION = "edits.create"
TYPE = "edit"
_OPTION_FIELDS = (
    "operations",
    "pad_ms",
    "fade_ms",
    "beep",
    "output",
    "stream",
    "delete_source",
    "retime_transcript_id",
)


def invalid_ranges(problems: edits.Problems) -> ApiError:
    fields: list[FieldError] = [field_error(name, message) for name, message in problems]
    return ApiError(422, ErrorCode.INVALID_RANGES, "The edit's ranges cannot be applied.", fields=fields)


@contextmanager
def _refusing_bad_edits() -> Generator[None]:
    """``InvalidRanges`` as 422 ``invalid_ranges``, any other ``InvalidEdit`` as
    ``invalid_params``."""
    try:
        yield
    except edits.InvalidRanges as exc:
        raise invalid_ranges(exc.problems) from None
    except edits.InvalidEdit as exc:
        raise invalid_params(field_error(name, message) for name, message in exc.problems) from None


def options_of(body: EditRequest) -> edits.EditOptions:
    """The edit with its defaults, or 422 naming every field that breaks a rule."""
    given = body.model_dump(mode="json", include=set(_OPTION_FIELDS))
    if isinstance(body.output, EditOutput):  # as sent: a preset named next to a ``format`` is refused
        if body.output.preset == CUSTOM:  # only a stored request and an answer name it
            raise invalid_params([field_error("output.preset", edits.PRESET_MESSAGE)])
        given["output"] = body.output.model_dump(mode="json", exclude_unset=True)
    with _refusing_bad_edits():
        return edits.parse(given)


async def with_segments(
    source: edit_segments.Source, file_id: uuid.UUID, options: edits.EditOptions
) -> edits.EditOptions:
    """The ranges of the operations by transcript segment added, or 422."""
    with _refusing_bad_edits():
        return await edit_segments.resolve(source, file_id, options)


def _stream_of(media: dict[str, Any], options: edits.EditOptions) -> dict[str, Any] | None:
    """The chosen stream's stored probe, or None when not known (``stream_not_found``
    is checked before: ``conversions.check_against_media``)."""
    streams = media.get("audio_streams")
    if not isinstance(streams, list) or options.stream >= len(streams):
        return None
    stream = streams[options.stream]
    return stream if isinstance(stream, dict) else None


def _check_source(file: FileRow, options: edits.EditOptions) -> None:
    """``delete_source`` deletes an upload with every copy made of it; a copy's own
    upload would keep the audio, so it is refused for anything else."""
    if options.delete_source and file.role != "source":
        message = "Only an uploaded file can be deleted with its edit; this file was made from another one."
        raise invalid_params([field_error("delete_source", message)])


def _check_split(conn: Connection, options: edits.EditOptions) -> None:
    """422 ``preset_unavailable`` for ``channels: split`` while a live media worker of an older
    release runs, which would fail the job, whatever the output's format."""
    if options.output.channels != conversions.Channels.SPLIT:
        return
    if capabilities.split_edits(conn) != conversions.Availability.UNAVAILABLE:
        return
    message = (
        "This deployment cannot run an edit with `channels: split` yet: a media worker of a release before 0.4.0 "
        "is running, which does not write one output per channel."
    )
    details = {"preset": options.output.preset, "channels": str(conversions.Channels.SPLIT)}
    raise ApiError(422, ErrorCode.PRESET_UNAVAILABLE, message, details=details)


def _check_against_media(conn: Connection, file: FileRow, options: edits.EditOptions) -> None:
    """What the file's probe already tells: the stream exists, the ranges start inside an
    audio-only recording, the media workers can write the output's format
    (``preset_unavailable``; for ``same`` only once the source's codec is known), and each range
    can be verified in the output's codec."""
    media: dict[str, Any] = file.media or {}
    check_against_media(file, options.stream)
    stream = _stream_of(media, options)
    # A video's or an estimated duration is its header's until decoded: the worker decides.
    duration = conversions.KnownMedia.of_json(media).exact_duration_ms
    problems = edits.out_of_bounds(options.ranges, duration) if duration is not None else []
    if problems:
        raise invalid_ranges(problems)
    if options.output.preset == edits.SAME and stream is None:
        return
    codec = stream.get("codec") if stream else None
    chosen = edits.resolve(options.output, codec if isinstance(codec, str) else None, media.get("container"))
    check_writable(conn, chosen)
    limit = duration if duration is not None else edits.MAX_MS
    applied = edits.apply(options.ranges, options.pad_ms, limit)
    short = edits.too_short(applied.ranges, edits.output_codec(chosen), options.fade_ms, edits.guard_ms(chosen))
    if short:
        raise invalid_ranges(short)


@dataclass(frozen=True)
class _Submit:
    key_id: uuid.UUID
    body: EditRequest
    options: edits.EditOptions
    idem: IdempotentCreate
    request_hash: str
    header: Header | None = None  # of a file nobody probed yet

    def __call__(self, conn: Connection, tenant: TenantContext) -> JobRow:
        check_priority(conn, tenant, self.body.priority)
        # FOR SHARE: a delete of the file waits until the job is in (and then refuses).
        admission.lock_tenant(conn, tenant)  # tenant, then file: the order every submit locks in
        file = readable(files.get(conn, tenant, self.body.file_id, lock="share"))
        _check_source(file, self.options)
        _check_split(conn, self.options)
        _check_against_media(conn, file, self.options)
        edit_retime.check(conn, tenant, self.options, file.id, self.idem.settings)
        webhooks.check_job_endpoint(conn, tenant, self.body.webhook_endpoint_id)
        given = reservations.Input(file, self.header, self.idem.settings)
        audio_ms = given.audio_ms
        admission.admit(conn, tenant, self.idem.settings, pools=(pools.MEDIA,), audio_ms=audio_ms)
        estimate = output_sizes.edit(self.options, given.source)
        reserved = admission.reserve_output(conn, tenant, self.idem.settings, estimate)
        expiry = new_job_expiry(retention.periods(conn, tenant, self.idem.settings))
        job = jobs.create(
            conn,
            tenant,
            jobs.NewJob(
                id=new_id(),
                type=TYPE,
                request={"edit": self.options.to_json(), "expiry": expiry.request},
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
    body = await forms.json_body(request, EditRequest)
    options = options_of(body)
    # What the request means, not how it was spelled (defaults filled in).
    rest = body.model_dump(mode="json", exclude=set(_OPTION_FIELDS))
    request_hash = fingerprint(OPERATION, {**rest, "edit": options.to_json()})
    submit = _Submit(key_id, body, options, idem, request_hash)

    async def create_job() -> Answer:
        source = edit_segments.Source(tenant, store, idem.settings)
        resolved = replace(
            submit,
            options=await with_segments(source, body.file_id, options),
            header=await reservations.peek(store, tenant, body.file_id),
        )
        async with abegin(tenant) as conn:
            job = await conn.run_sync(resolved, tenant)
        return job_created(job)

    async def known() -> str:
        return request_hash

    return await idempotent(idem, known_hash=request_hash, fingerprint_body=known, create=create_job)
