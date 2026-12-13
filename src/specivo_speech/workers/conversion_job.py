"""A conversion job, run by a worker of the ``media`` pool from start to end.

The worker copies the input into a scratch directory of the job's own, converts it as
the job's request says (``request.conversion``, see ``core.conversions``) once its probe
shows that the outputs fit in the tenant's storage (``workers.output_room``), and checks every
output (``media.convert``: format, decoded duration, expected duration). Then,
in one transaction: the job's result (conditional on the job still being ours), the
outputs as files (``role: converted``, ``derived_from`` the input, under the tenant's
keys), the probe on the input when it had none, a usage record, the ``job.succeeded``
outbox event and the job event. Nothing is reported done that was not checked; a
failure leaves no output behind.

The result: ``output_file_ids`` (one, or one per channel in channel order with
``split``), ``outputs`` (each one's format and source channel), and a ``time_map``
(``core.timemap``) from the input's timeline to the outputs' (the identity, or the
clip).

Outcomes are those of the media pool (``workers.media_steps``): a refusal fails the job
at once with its fixed code, a tool killed from outside is retried once, a stop request
stops it. The input stays (``retention.source: delete_on_success`` releases it after
success, when no other job reads it).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import conversions, output_sizes, pools, timemap, webhook_events
from specivo_speech.core.errors import InvalidJobRequest, MediaRefused, SourceMissing
from specivo_speech.core.retention import stored_secs
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.convert import Converted, convert
from specivo_speech.media.policy import Hooks, MediaPolicy
from specivo_speech.media.room import require_room
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import files, job_events, jobs, outbox, usage
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.media_steps import StoredOutput, copy_in, run_tools, store_output
from specivo_speech.workers.output_room import OutputRoom
from specivo_speech.workers.steps import LostClaim, input_file, job_scratch, release_source, remove_quietly, set_stage
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.conversion")

CONVERTING = "converting"
ROLE = "converted"


@dataclass(frozen=True)
class Request:
    """The job's conversion as stored at submission; unknown keys ignored."""

    options: conversions.Options
    source_retention: str

    @classmethod
    def of(cls, job: JobRow) -> Request:
        given = _mapping(job.request.get("conversion"))
        try:
            options = conversions.parse(dict(given))
        except conversions.InvalidOptions as exc:
            raise InvalidJobRequest(str(exc)) from exc
        retention = _mapping(given.get("retention")).get("source") or "keep"
        return cls(options=options, source_retention=str(retention))


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def result_of(
    job: JobRow, options: conversions.Options, converted: Converted, stored: list[StoredOutput]
) -> dict[str, Any]:
    """The job's result: the outputs in order, their formats, and the time map."""
    ids = [str(s.file_id) for s in stored]
    outputs = [
        {"file_id": file_id, "channel": out.channel, **out.format.describe(), "duration_ms": out.info.duration_ms}
        for file_id, out in zip(ids, converted.outputs, strict=True)
    ]
    only = stored[0].file_id if len(stored) == 1 else None
    mapped = timemap.for_conversion(
        timemap.Ids(job.id, job.input_file_id, only),
        source_duration_ms=converted.source.duration_ms if converted.source_duration_known else None,
        output_duration_ms=converted.outputs[0].info.duration_ms or 0,
        clip_start_ms=(options.start_ms or 0) if options.clipped else None,
    )
    return {"output_file_ids": ids, "outputs": outputs, "time_map": mapped}


@dataclass(frozen=True)
class _Done:
    """What a run produced: the conversion, checked, and its outputs in the blob store."""

    options: conversions.Options
    converted: Converted
    stored: list[StoredOutput]


def _finish(job: JobRow, worker_id: uuid.UUID, done: _Done) -> None:
    """The job's one finishing transaction (see the module docstring). The input is
    locked ``FOR UPDATE`` (against a delete) and must still be ``ready``."""
    tenant = TenantContext(job.tenant_id)
    converted, stored = done.converted, done.stored
    result = result_of(job, done.options, converted, stored)
    with begin(tenant) as conn:
        if not jobs.succeed(conn, tenant, job.id, worker_id=worker_id, result=result):
            raise LostClaim(str(job.id))
        source = files.get(conn, tenant, job.input_file_id, lock="update") if job.input_file_id else None
        if source is None or source.status != "ready":
            raise SourceMissing("the job's input file was deleted while it was converted")
        if source.media is None and converted.source_duration_known:
            files.set_media(conn, tenant, source.id, converted.source.to_json())
        for out, blob in zip(converted.outputs, stored, strict=True):
            files.create_derived(
                conn,
                tenant,
                files.NewDerivedFile(
                    id=blob.file_id,
                    derived_from_id=source.id,
                    role=ROLE,
                    blob_key=blob.key,
                    size=blob.blob.size,
                    sha256=blob.blob.sha256,
                    media=out.info.to_json(),
                    keep_secs=stored_secs(job.request, "output_days"),
                ),
            )
        used = Usage(
            kind=pools.CONVERSION,
            key_id=job.key_id,
            job_id=job.id,
            audio_ms=sum(out.info.duration_ms or 0 for out in converted.outputs),
            compute_ms=int(converted.tool_secs * 1000),
            device="cpu",
        )
        usage.add(conn, tenant, used)
        ids = result["output_file_ids"]
        outbox.add(
            conn,
            tenant,
            event_type=webhook_events.JOB_SUCCEEDED,
            subject_id=job.id,
            payload=webhook_events.outputs_made(job.id, ids),
        )
        job_events.add(conn, tenant, job.id, "succeeded", {"output_file_ids": ids})
    used.count_processed(tenant)


def _store_all(blobs: TenantBlobs, converted: Converted) -> list[StoredOutput]:
    stored: list[StoredOutput] = []
    try:
        for out in converted.outputs:
            stored.append(store_output(blobs, out.path))
    except BaseException:
        for blob in stored:
            remove_quietly(blobs, blob.key)
        raise
    return stored


@dataclass(frozen=True)
class _Work:
    """One run of the job: its input in the scratch directory, and how it is converted."""

    job: JobRow
    source: FileRow
    directory: Path
    request: Request

    def convert(self, worker_id: uuid.UUID, policy: MediaPolicy, stop: StopSignal) -> Converted:
        options = self.request.options
        estimate = partial(output_sizes.conversion_bytes, options)
        room = OutputRoom(self.job, worker_id, self.source, policy, estimate, options.stream)

        def run() -> Converted:
            return convert(self.directory / "input", self.directory, options, policy, Hooks(stop.is_set, room))

        return run_tools(self.job, self.source, run, stop)


def process(job: JobRow, worker_id: uuid.UUID, store: BlobStore, policy: MediaPolicy, stop: StopSignal) -> None:
    """Run a claimed conversion job to success. Raises ``MediaRefused`` for a refused
    file, ``StopRequested`` when stopped, anything else for a failure worth another
    attempt (the caller records it)."""
    tenant = TenantContext(job.tenant_id)
    blobs = store.for_tenant(tenant)
    request = Request.of(job)
    with begin(tenant) as conn:
        source = input_file(conn, tenant, job)
    if (source.bytes or 0) > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    stop.check()
    set_stage(tenant, job, worker_id, CONVERTING, {"file_id": str(source.id)})
    with job_scratch(store.scratch_dir, job.id) as work:
        require_room(work, source.bytes or 0)  # the outputs: ``media.convert``, once probed
        copy_in(blobs, source, work / "input", policy.max_input_bytes, stop)
        converted = _Work(job, source, work, request).convert(worker_id, policy, stop)
        # Finishing: a lost lease or a cancel stops it here, before anything is stored.
        stop.finishing.set()
        stop.check_finishing()
        stored = _store_all(blobs, converted)
        try:
            _finish(job, worker_id, _Done(request.options, converted, stored))
        except BaseException as exc:
            if commit_outcome_unknown(exc):
                kept = ", ".join(str(s.file_id) for s in stored)
                log.warning("Job %s: the connection broke while finishing; outputs %s kept", job.id, kept)
            else:
                for blob in stored:
                    remove_quietly(blobs, blob.key)
            raise
    release_source(blobs, job, source, request.source_retention)
    log.info("Job %s converted (%d outputs, %.1fs of tools)", job.id, len(stored), converted.tool_secs)
