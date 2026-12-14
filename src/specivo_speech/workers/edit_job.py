"""An edit job, run by a worker of the ``media`` pool from start to end. Added in 0.2.0.

The worker copies the input into a scratch directory of the job's own, edits it as the
job's request says (``request.edit``, see ``core.edits``) once its probe shows that the outputs
fit in the tenant's storage (``workers.output_room``), and checks each output
(``media.edit``: format, decoded length, silent and beeped ranges measured). Then, in
one transaction: the job's result (conditional on the job still being ours), each output
as a file (``role: edited``, ``derived_from`` the input), the decoded duration as the
input's probe when it had none, a usage record (``kind: edit``), with ``delete_source``
the deletion of the input and of every file that holds its audio (``store.repos.
deletions``: tombstones and a receipt), with ``retime_transcript_id`` the input's
transcript on the outputs' timeline (``workers.edit_transcript``; with ``delete_source``
the old one goes with the input), the ``job.succeeded`` outbox event and the job event.
After the commit the deleted files' blobs are removed and the receipt completed
in a short transaction of its own; a blob that cannot be removed belongs to no live
file, and the blob sweep removes it. Nothing is reported done that was not checked; a
failure leaves no output behind and deletes nothing.

The result: ``output_file_ids`` (one, or with ``channels: split`` one per channel in channel
order), ``outputs`` (their formats), ``time_map`` (``core.timemap``; every output shares it),
``applied`` (the ranges as they ran), ``verification`` (what the checks measured, the worst of
them), ``source_deleted``, ``deletion_receipt`` and ``retimed_transcript_id``.
Warnings: ``range_clamped`` (a range ended after the recording), ``source_in_use`` (another
job reads the input or a file that goes with it: nothing was deleted), ``text_not_trimmed``
(segments of the new transcript that may hold what a range removed).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import Connection

from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import edits, output_sizes, pools, timemap, webhook_events
from specivo_speech.core.errors import FileInUse, InvalidJobRequest, MediaRefused, SourceMissing
from specivo_speech.core.ids import new_id
from specivo_speech.core.retention import stored_secs
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.convert import Output
from specivo_speech.media.edit import Edited, edit
from specivo_speech.media.policy import Hooks, MediaPolicy
from specivo_speech.media.room import require_room
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import deletions, files, job_events, jobs, outbox, transcripts, usage
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.rows import DeletionReceiptRow, FileRow, JobRow
from specivo_speech.transcript.retime import Retimed
from specivo_speech.workers import edit_transcript
from specivo_speech.workers.edit_transcript import Carried
from specivo_speech.workers.media_steps import StoredOutput, copy_in, run_tools, store_output
from specivo_speech.workers.output_room import OutputRoom
from specivo_speech.workers.steps import (
    LostClaim,
    finish_deletion,
    input_file,
    job_scratch,
    remove_quietly,
    set_stage,
    write_transcript,
)
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.edit")

EDITING = "editing"
ROLE = "edited"


def options_of(job: JobRow) -> edits.EditOptions:
    """The job's edit as stored at submission; unknown keys ignored."""
    given = job.request.get("edit")
    try:
        return edits.parse(given if isinstance(given, Mapping) else {})
    except edits.InvalidEdit as exc:
        raise InvalidJobRequest(str(exc)) from exc


def _warnings(edited: Edited, kept_source: bool, carried: Carried | None) -> list[dict[str, Any]]:
    found = carried.warnings() if carried is not None else []
    if edited.applied.clamped:
        found.append(
            {
                "code": "range_clamped",
                "message": "Ranges that ended after the recording were clamped to its end.",
                "segments": edited.applied.clamped,
            }
        )
    if kept_source:
        found.append(
            {
                "code": "source_in_use",
                "message": "Another queued or running job reads the input or a file made from it; nothing was "
                "deleted. Delete the input when that job is done.",
            }
        )
    return found


def _time_map(job: JobRow, edited: Edited, ids: list[uuid.UUID]) -> dict[str, Any]:
    return timemap.for_edit(
        timemap.Ids(job.id, job.input_file_id, ids[0] if len(ids) == 1 else None),
        source_duration_ms=edited.source.duration_ms or 0,
        output_duration_ms=edited.output.info.duration_ms or 0,
        ranges=[(str(r.action), r.start_ms, r.end_ms) for r in edited.applied.ranges],
    )


def result_of(done: _Done) -> dict[str, Any]:
    """The job's result before any deletion (``source_deleted`` false)."""
    edited = done.edited
    outputs = [
        {
            "file_id": str(blob.file_id),
            "channel": out.channel,
            **out.format.describe(),
            "duration_ms": out.info.duration_ms,
        }
        for out, blob in zip(edited.outputs, done.stored, strict=True)
    ]
    return {
        "output_file_ids": [str(blob.file_id) for blob in done.stored],
        "outputs": outputs,
        "time_map": done.time_map,
        "applied": [r.to_json() for r in edited.applied.ranges],
        "verification": edited.verification,
        "source_deleted": False,
        "deletion_receipt": None,
        "retimed_transcript_id": str(done.carried.new.id) if done.carried is not None else None,
    }


@dataclass(frozen=True)
class _Done:
    options: edits.EditOptions
    edited: Edited
    stored: list[StoredOutput]  # one per output, in their order
    time_map: dict[str, Any]
    carried: Carried | None = None  # with ``retime_transcript_id``


@dataclass(frozen=True)
class _Made:
    """What the tools and the re-timing made, before anything is stored."""

    options: edits.EditOptions
    edited: Edited
    output_ids: list[uuid.UUID]
    time_map: dict[str, Any]
    old: edit_transcript.Found | None = None
    retimed: Retimed | None = None


def _receipt(deletion: deletions.Deletion, row: DeletionReceiptRow | None) -> dict[str, Any] | None:
    """The receipt as the job succeeds: its blobs are removed right after the commit
    (``GET /v1/deletion-receipts/{id}`` shows how many went, and when)."""
    if deletion.receipt_id is None or row is None:
        return None
    return {
        "id": str(deletion.receipt_id),
        "cause": row.cause,
        "file_ids": [str(f) for f in deletion.file_ids],
        "transcript_ids": [str(t) for t in deletion.transcript_ids],
        "key_id": str(row.key_id) if row.key_id else None,
        "job_id": str(row.job_id) if row.job_id else None,
        "blobs": row.blobs,
        "blobs_removed": 0,
        "deleted_at": row.created_at.isoformat(),
        "completed_at": None,
    }


def _plan_deletion(
    conn: Connection, tenant: TenantContext, job: JobRow, carried: Carried | None
) -> deletions.Deletion | None:
    """Inside the finishing transaction: mark the input, what holds its audio (the edit's
    own output holds other audio and stays) and the transcript that was re-timed deleted,
    with a receipt. None when another job reads one of the files: nothing is marked."""
    told = (carried.old_id,) if carried is not None else ()
    asked = deletions.Asked("delete_source", key_id=job.key_id, job_id=job.id, transcript_ids=told)
    try:
        with conn.begin_nested():
            sources = [job.input_file_id] if job.input_file_id else []
            return deletions.delete_files(conn, tenant, sources, asked)
    except FileInUse:
        log.info("Job %s: its source stays, another job reads it", job.id)
        return None


def _finish(job: JobRow, worker_id: uuid.UUID, done: _Done) -> deletions.Deletion | None:
    """The job's one finishing transaction (see the module docstring). The input is
    locked ``FOR UPDATE`` (against a delete) and must still be ``ready``. Returns what
    ``delete_source`` marked deleted, whose blobs the caller removes after the commit."""
    tenant = TenantContext(job.tenant_id)
    edited, carried = done.edited, done.carried
    result = result_of(done)
    with begin(tenant) as conn:
        source = files.get(conn, tenant, job.input_file_id, lock="update") if job.input_file_id else None
        if source is None or source.status != "ready":
            raise SourceMissing("the job's input file was deleted while it was edited")
        if source.media is None:
            files.set_media(conn, tenant, source.id, edited.source.to_json())
        for output, blob in zip(edited.outputs, done.stored, strict=True):
            _create_output(conn, job, source, output, blob)
        if carried is not None:
            edit_transcript.still_there(conn, tenant, carried.old_id)
            transcripts.create(conn, tenant, carried.new)
        deletion = _plan_deletion(conn, tenant, job, carried) if done.options.delete_source else None
        if deletion is not None and deletion.receipt_id is not None:
            receipt = _receipt(deletion, deletions.get(conn, tenant, deletion.receipt_id))
        else:
            receipt = None
        result |= {"source_deleted": receipt is not None, "deletion_receipt": receipt}
        if not jobs.succeed(conn, tenant, job.id, worker_id=worker_id, result=result):
            raise LostClaim(str(job.id))
        warnings = _warnings(edited, done.options.delete_source and deletion is None, carried)
        if warnings:
            jobs.set_warnings(conn, tenant, job.id, warnings)
        used = Usage(
            kind=pools.EDIT,
            key_id=job.key_id,
            job_id=job.id,
            audio_ms=sum(out.info.duration_ms or 0 for out in edited.outputs),  # as a split conversion
            compute_ms=int(edited.tool_secs * 1000),
            device="cpu",
        )
        usage.add(conn, tenant, used)
        retimed_id = carried.new.id if carried is not None else None
        payload = webhook_events.outputs_made(job.id, result["output_file_ids"], retimed_id)
        outbox.add(conn, tenant, event_type=webhook_events.JOB_SUCCEEDED, subject_id=job.id, payload=payload)
        job_events.add(conn, tenant, job.id, "succeeded", {**payload, "source_deleted": receipt is not None})
    used.count_processed(tenant)
    return deletion


def _create_output(conn: Connection, job: JobRow, source: FileRow, output: Output, blob: StoredOutput) -> None:
    files.create_derived(
        conn,
        TenantContext(job.tenant_id),
        files.NewDerivedFile(
            id=blob.file_id,
            derived_from_id=source.id,
            role=ROLE,
            blob_key=blob.key,
            size=blob.blob.size,
            sha256=blob.blob.sha256,
            media=output.info.to_json(),
            keep_secs=stored_secs(job.request, "output_days"),
        ),
    )


def _run(
    job: JobRow, source: FileRow, directory: Path, room: OutputRoom, stop: StopSignal
) -> tuple[edits.EditOptions, Edited]:
    options = options_of(job)

    def run() -> Edited:
        return edit(directory / "input", directory, options, room.policy, Hooks(stop.is_set, room))

    return options, run_tools(job, source, run, stop)


def _store(job: JobRow, worker_id: uuid.UUID, blobs: TenantBlobs, made: _Made) -> deletions.Deletion | None:
    """The outputs' and the new transcript's content, then the finishing transaction; when
    that fails none of it stays."""
    keys: list[str] = []
    try:
        stored: list[StoredOutput] = []
        for output, file_id in zip(made.edited.outputs, made.output_ids, strict=True):
            stored.append(store_output(blobs, output.path, file_id))
            keys.append(stored[-1].key)
        carried = None
        if made.old is not None and made.retimed is not None:
            new = write_transcript(job, blobs, made.retimed.document)
            keys.append(new.blob_key)
            carried = Carried(made.old.row.id, new, made.retimed.not_trimmed)
        return _finish(job, worker_id, _Done(made.options, made.edited, stored, made.time_map, carried))
    except BaseException as exc:
        if commit_outcome_unknown(exc):
            log.warning("Job %s: the connection broke while finishing; blobs %s kept", job.id, keys)
        else:
            for key in keys:
                remove_quietly(blobs, key)
        raise


def process(job: JobRow, worker_id: uuid.UUID, store: BlobStore, policy: MediaPolicy, stop: StopSignal) -> None:
    """Run a claimed edit job to success. Raises ``MediaRefused`` for a refused file,
    ``StopRequested`` when stopped, anything else for a failure worth another attempt
    (the caller records it)."""
    tenant = TenantContext(job.tenant_id)
    blobs = store.for_tenant(tenant)
    asked = options_of(job)  # a request that cannot run fails before any work
    with begin(tenant) as conn:
        source = input_file(conn, tenant, job)
        old = edit_transcript.find(conn, tenant, asked.retime_transcript_id)
    if (source.bytes or 0) > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    stop.check()
    set_stage(tenant, job, worker_id, EDITING, {"file_id": str(source.id)})
    with job_scratch(store.scratch_dir, job.id) as work:
        require_room(work, source.bytes or 0)  # the PCM and the output: ``media.edit``, once probed
        copy_in(blobs, source, work / "input", policy.max_input_bytes, stop)
        room = OutputRoom(job, worker_id, source, policy, partial(output_sizes.edit_bytes, asked), asked.stream)
        options, edited = _run(job, source, work, room, stop)
        ids = [new_id() for _ in edited.outputs]
        mapped = _time_map(job, edited, ids)
        retimed = None
        if old is not None:
            stop.check()
            retimed = edit_transcript.carry(blobs, old, job, (mapped, ids[0]))
        # Finishing: a lost lease or a cancel stops it here, before anything is stored.
        stop.finishing.set()
        stop.check_finishing()
        deletion = _store(job, worker_id, blobs, _Made(options, edited, ids, mapped, old, retimed))
    if deletion is not None:
        finish_deletion(blobs, deletion)
    log.info("Job %s edited (%d ranges, %.1fs of tools)", job.id, len(edited.applied.ranges), edited.tool_secs)
