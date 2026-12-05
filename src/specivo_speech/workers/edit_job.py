"""An edit job, run by a worker of the ``media`` pool from start to end. Added in 0.2.0.

The worker copies the input into a scratch directory of the job's own, edits it as the
job's request says (``request.edit``, see ``core.edits``) and checks the output
(``media.edit``: format, decoded length, silent and beeped ranges measured). Then, in
one transaction: the job's result (conditional on the job still being ours), the output
as a file (``role: edited``, ``derived_from`` the input), the decoded duration as the
input's probe when it had none, a usage record (``kind: edit``), with ``delete_source``
the deletion of the input and of every file that holds its audio (``store.repos.
deletions``: tombstones and a receipt), the ``job.succeeded`` outbox event and the job
event. After the commit the deleted files' blobs are removed and the receipt completed
in a short transaction of its own; a blob that cannot be removed belongs to no live
file, and the blob sweep removes it. Nothing is reported done that was not checked; a
failure leaves no output behind and deletes nothing.

The result: ``output_file_ids`` (one), ``outputs`` (its format), ``time_map``
(``core.timemap``), ``applied`` (the ranges as they ran), ``verification`` (what the
check measured), ``source_deleted`` and ``deletion_receipt``. Warnings:
``range_clamped`` (a range ended after the recording), ``source_in_use`` (another job
reads the input or a file that goes with it: nothing was deleted).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Connection

from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import edits, timemap
from specivo_speech.core.errors import FileInUse, InvalidJobRequest, MediaRefused, SourceMissing
from specivo_speech.core.retention import stored_secs
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.edit import Edited, edit
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import deletions, files, job_events, jobs, outbox, usage
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.rows import DeletionReceiptRow, FileRow, JobRow
from specivo_speech.workers.media_steps import StoredOutput, copy_in, require_room, run_tools, store_output
from specivo_speech.workers.steps import LostClaim, input_file, job_scratch, remove_blobs, remove_quietly, set_stage
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.edit")

_SCRATCH_SLACK_BYTES = 64 * 1024 * 1024

EDITING = "editing"
ROLE = "edited"


def options_of(job: JobRow) -> edits.EditOptions:
    """The job's edit as stored at submission; unknown keys ignored."""
    given = job.request.get("edit")
    try:
        return edits.parse(given if isinstance(given, Mapping) else {})
    except edits.InvalidEdit as exc:
        raise InvalidJobRequest(str(exc)) from exc


def _warnings(edited: Edited, kept_source: bool) -> list[dict[str, Any]]:
    found = []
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


def result_of(job: JobRow, edited: Edited, stored: StoredOutput) -> dict[str, Any]:
    """The job's result before any deletion (``source_deleted`` false)."""
    out = edited.output
    mapped = timemap.for_edit(
        timemap.Ids(job.id, job.input_file_id, stored.file_id),
        source_duration_ms=edited.source.duration_ms or 0,
        output_duration_ms=out.info.duration_ms or 0,
        ranges=[(str(r.action), r.start_ms, r.end_ms) for r in edited.applied.ranges],
    )
    described = {"file_id": str(stored.file_id), "channel": None, **out.format.describe()}
    return {
        "output_file_ids": [str(stored.file_id)],
        "outputs": [{**described, "duration_ms": out.info.duration_ms}],
        "time_map": mapped,
        "applied": [r.to_json() for r in edited.applied.ranges],
        "verification": edited.verification,
        "source_deleted": False,
        "deletion_receipt": None,
    }


@dataclass(frozen=True)
class _Done:
    options: edits.EditOptions
    edited: Edited
    stored: StoredOutput


def _receipt(deletion: deletions.Deletion, row: DeletionReceiptRow | None) -> dict[str, Any] | None:
    """The receipt as the job succeeds: its blobs are removed right after the commit
    (``GET /v1/deletion-receipts/{id}`` shows how many went, and when)."""
    if deletion.receipt_id is None or row is None:
        return None
    return {
        "id": str(deletion.receipt_id),
        "cause": row.cause,
        "file_ids": [str(f) for f in deletion.file_ids],
        "key_id": str(row.key_id) if row.key_id else None,
        "job_id": str(row.job_id) if row.job_id else None,
        "blobs": row.blobs,
        "blobs_removed": 0,
        "deleted_at": row.created_at.isoformat(),
        "completed_at": None,
    }


def _plan_deletion(conn: Connection, tenant: TenantContext, job: JobRow) -> deletions.Deletion | None:
    """Inside the finishing transaction: mark the input and what holds its audio deleted
    (the edit's own output holds other audio and stays), with a receipt. None when
    another job reads one of them: nothing is marked."""
    asked = deletions.Asked("delete_source", key_id=job.key_id, job_id=job.id)
    try:
        with conn.begin_nested():
            return deletions.delete_files(conn, tenant, [job.input_file_id] if job.input_file_id else [], asked)
    except FileInUse:
        log.info("Job %s: its source stays, another job reads it", job.id)
        return None


def _finish(job: JobRow, worker_id: uuid.UUID, done: _Done) -> deletions.Deletion | None:
    """The job's one finishing transaction (see the module docstring). The input is
    locked ``FOR UPDATE`` (against a delete) and must still be ``ready``. Returns what
    ``delete_source`` marked deleted, whose blobs the caller removes after the commit."""
    tenant = TenantContext(job.tenant_id)
    edited, stored = done.edited, done.stored
    result = result_of(job, edited, stored)
    with begin(tenant) as conn:
        source = files.get(conn, tenant, job.input_file_id, lock="update") if job.input_file_id else None
        if source is None or source.status != "ready":
            raise SourceMissing("the job's input file was deleted while it was edited")
        if source.media is None:
            files.set_media(conn, tenant, source.id, edited.source.to_json())
        _create_output(conn, job, source, edited, stored)
        deletion = _plan_deletion(conn, tenant, job) if done.options.delete_source else None
        if deletion is not None and deletion.receipt_id is not None:
            receipt = _receipt(deletion, deletions.get(conn, tenant, deletion.receipt_id))
        else:
            receipt = None
        result |= {"source_deleted": receipt is not None, "deletion_receipt": receipt}
        if not jobs.succeed(conn, tenant, job.id, worker_id=worker_id, result=result):
            raise LostClaim(str(job.id))
        warnings = _warnings(edited, kept_source=done.options.delete_source and deletion is None)
        if warnings:
            jobs.set_warnings(conn, tenant, job.id, warnings)
        usage.add(
            conn,
            tenant,
            Usage(
                kind="edit",
                key_id=job.key_id,
                job_id=job.id,
                audio_ms=edited.output.info.duration_ms or 0,
                compute_ms=int(edited.tool_secs * 1000),
                device="cpu",
            ),
        )
        payload = {"job_id": str(job.id), "output_file_ids": result["output_file_ids"]}
        outbox.add(conn, tenant, event_type="job.succeeded", subject_id=job.id, payload=payload)
        job_events.add(conn, tenant, job.id, "succeeded", {**payload, "source_deleted": receipt is not None})
    return deletion


def _remove_deleted(blobs: TenantBlobs, deletion: deletions.Deletion | None) -> None:
    """After the commit: the deleted files' blobs, then the receipt's count and time."""
    if deletion is None or deletion.receipt_id is None:
        return
    removed = remove_blobs(blobs, deletion.keys)
    try:
        with begin(blobs.tenant) as conn:
            deletions.complete(conn, blobs.tenant, deletion.receipt_id, removed)
    except Exception:  # the job succeeded; the receipt stays open, the sweep still runs
        log.warning("Could not complete deletion receipt %s", deletion.receipt_id, exc_info=True)


def _create_output(conn: Connection, job: JobRow, source: FileRow, edited: Edited, blob: StoredOutput) -> None:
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
            media=edited.output.info.to_json(),
            keep_secs=stored_secs(job.request, "output_days"),
        ),
    )


def _run(
    job: JobRow, source: FileRow, directory: Path, policy: MediaPolicy, stop: StopSignal
) -> tuple[edits.EditOptions, Edited]:
    options = options_of(job)

    def run() -> Edited:
        return edit(directory / "input", directory, options, policy, stop.is_set)

    return options, run_tools(job, source, run, stop)


def process(job: JobRow, worker_id: uuid.UUID, store: BlobStore, policy: MediaPolicy, stop: StopSignal) -> None:
    """Run a claimed edit job to success. Raises ``MediaRefused`` for a refused file,
    ``StopRequested`` when stopped, anything else for a failure worth another attempt
    (the caller records it)."""
    tenant = TenantContext(job.tenant_id)
    blobs = store.for_tenant(tenant)
    options_of(job)  # a request that cannot run fails before any work
    with begin(tenant) as conn:
        source = input_file(conn, tenant, job)
    if (source.bytes or 0) > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    stop.check()
    set_stage(tenant, job, worker_id, EDITING, {"file_id": str(source.id)})
    with job_scratch(store.scratch_dir, job.id) as work:
        require_room(work, (source.bytes or 0) + _SCRATCH_SLACK_BYTES)
        copy_in(blobs, source, work / "input", policy.max_input_bytes, stop)
        options, edited = _run(job, source, work, policy, stop)
        # Finishing: a lost lease or a cancel stops it here, before anything is stored.
        stop.finishing.set()
        stop.check_finishing()
        stored = store_output(blobs, edited.output.path)
        try:
            deletion = _finish(job, worker_id, _Done(options, edited, stored))
        except BaseException as exc:
            if commit_outcome_unknown(exc):
                log.warning("Job %s: the connection broke while finishing; output %s kept", job.id, stored.file_id)
            else:
                remove_quietly(blobs, stored.key)
            raise
    _remove_deleted(blobs, deletion)
    log.info("Job %s edited (%d ranges, %.1fs of tools)", job.id, len(edited.applied.ranges), edited.tool_secs)
