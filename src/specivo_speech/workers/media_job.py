"""The ``prepare`` stage of a transcription job, run by a worker of the ``media`` pool.

A transcription job starts in the ``media`` pool unless its input already has
recognition audio. The media worker copies the input into a scratch directory of the
job's own, probes it, converts it with the ``recognition`` preset and checks the
output (``media.prepare``), stores the audio as a derived file of the input (role
``recognition``, under the tenant's keys) and the probe on the input's row, and hands
the job over to the ``inference`` pool, all in one transaction. A media worker never
loads a model; an inference worker never starts ffmpeg. The tools see only the job's
scratch directory (``media.launcher``): this worker copies the input in and the
output out.

Outcomes:

- a refusal (no audio, a playlist, too long, unreadable, ...) fails the job at once
  with its fixed code and leaves nothing behind; a tool that crashed on the file is
  logged as a warning with the file's checksum (a decoder bug the file may exploit);
- a tool killed from outside (the out-of-memory killer) is retried once (its
  ``retry_scheduled`` event says ``cause: tool_killed``); killed again on the next
  attempt, the job fails with ``media_failed``. A kill after another kind of failure
  gets its own retry;
- a stop request (lost lease, cancel, shutdown) kills the running tool and stops the
  job at once;
- the input already has recognition audio (another job made it, or the input is
  recognition audio itself): the job is handed over without any work; when another
  job stored its copy while this one was converting, this job uses that copy and
  removes its own (one live copy per file: ``uq_files_recognition_copy``);
- the input was deleted meanwhile: ``source_missing``, and the converted audio is not
  kept (the input is locked ``FOR UPDATE`` while the copy is recorded).
"""

from __future__ import annotations

import logging
import shutil
import uuid
from pathlib import Path

from sqlalchemy import Connection

from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import metrics, pools, quotas
from specivo_speech.core.errors import MediaRefused, ScratchFull, SourceMissing
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import Prepared, prepare_recognition
from specivo_speech.media.presets import RECOGNITION
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import consumption, files, job_events, jobs, tenants
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.media_steps import StoredOutput, copy_in, run_tools, store_output
from specivo_speech.workers.steps import HandedOver, hand_over, input_file, job_scratch, remove_quietly, set_stage
from specivo_speech.workers.supervisor import StopSignal

_copy_in = copy_in  # a module name of its own: tests replace it

log = logging.getLogger("daemon.media")

PREPARING = "preparing"

# Room the scratch directory keeps free besides the input and the output.
_SCRATCH_SLACK_BYTES = 64 * 1024 * 1024


def _room_needed(size: int, policy: MediaPolicy) -> int:
    """The input, the largest recognition audio its size can hold, and some slack."""
    longest = min(policy.max_duration_secs, size / (policy.min_bitrate_kbps * 125))
    return size + RECOGNITION.max_output_bytes(longest + 1) + _SCRATCH_SLACK_BYTES


def _check_room(work: Path, size: int, policy: MediaPolicy) -> None:
    """Enough free room for this file in this daemon's scratch. Not a reservation: two
    daemons sharing a scratch volume could both pass and together fill it (their
    conversions then fail and are retried), so each media daemon has a volume of its own."""
    free = shutil.disk_usage(work).free
    if free < _room_needed(size, policy):
        raise ScratchFull(f"scratch has {free} bytes free, the file needs {_room_needed(size, policy)}")


def _store(blobs: TenantBlobs, prepared: Prepared) -> StoredOutput:
    return store_output(blobs, prepared.path)


def _over_audio_quota(conn: Connection, tenant: TenantContext, policy: MediaPolicy) -> bool:
    """With the job's probed audio recorded: the tenant's batch audio of the UTC day or
    month (usage plus every open job) is past its quota. The submit counted an estimate
    from the size; a low bit rate holds more than it, so the real length is checked here.
    The tenant's row is locked by the caller."""
    own = tenants.get_own(conn, tenant, lock=True)
    held = own.quotas if own else None
    open_ms: int | None = None
    for name, period in ((quotas.AUDIO_HOURS_PER_DAY, "day"), (quotas.AUDIO_HOURS_PER_MONTH, "month")):
        hours = quotas.limit(held, name, policy)
        if not hours:
            continue
        if open_ms is None:
            open_ms = consumption.open_jobs(conn, tenant).open_audio_ms
        if consumption.used_audio_ms(conn, tenant, period, recognize=False) + open_ms > hours * 3_600_000:
            return True
    return False


def _record(
    job: JobRow, worker_id: uuid.UUID, prepared: Prepared, stored: StoredOutput, policy: MediaPolicy
) -> tuple[HandedOver, bool]:
    """One transaction: the probe on the input, the derived file, the event, and the
    hand-over to the inference pool; the outcome, and whether an existing copy was used.
    The input is locked (``FOR UPDATE``: against a delete, and against another job of
    the same file recording at the same time, which waits here and then sees this
    copy) and must still be ``ready``. When another job stored the file's recognition
    audio meanwhile, that copy is used and ``stored`` is not recorded (the caller
    removes it). Rolled back when the job is no longer ours, or when the probed audio
    takes the tenant past its audio quota (``MediaRefused("quota_exceeded")``). The
    tenant's row is locked first (tenant, then file: the order of every submit)."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        tenants.get_own(conn, tenant, lock=True)
        source = files.get(conn, tenant, job.input_file_id, lock="update") if job.input_file_id else None
        if source is None or source.status != "ready":
            raise SourceMissing("the job's input file was deleted while it was prepared")
        files.set_media(conn, tenant, source.id, prepared.source.to_json())
        existing = files.recognition_copy(conn, tenant, source.id)
        if existing is None:
            files.create_derived(
                conn,
                tenant,
                files.NewDerivedFile(
                    id=stored.file_id,
                    derived_from_id=source.id,
                    role="recognition",
                    blob_key=stored.key,
                    size=stored.blob.size,
                    sha256=stored.blob.sha256,
                    media=prepared.output.to_json(),
                ),
            )
        copy_id = stored.file_id if existing is None else existing.id
        if prepared.output.duration_ms is not None:  # the quotas count it from now on
            jobs.set_audio_ms(conn, tenant, job.id, worker_id=worker_id, audio_ms=prepared.output.duration_ms)
            if _over_audio_quota(conn, tenant, policy):
                raise MediaRefused("quota_exceeded")
        job_events.add(
            conn,
            tenant,
            job.id,
            "prepared",
            {"file_id": str(copy_id), "duration_ms": prepared.output.duration_ms},
        )
        return hand_over(conn, job, worker_id, pools.INFERENCE), existing is not None


def _already_prepared(job: JobRow, worker_id: uuid.UUID, source: FileRow) -> HandedOver | None:
    """The job's input has recognition audio already: hand the job over as it is."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        if source.role != "recognition" and files.recognition_copy(conn, tenant, source.id) is None:
            return None
        return hand_over(conn, job, worker_id, pools.INFERENCE)


def _prepare(job: JobRow, source: FileRow, work: Path, policy: MediaPolicy, stop: StopSignal) -> Prepared:
    """Run the tools; a refusal of a crashed tool is logged, a killed one retried once."""
    return run_tools(job, source, lambda: prepare_recognition(work / "input", work, policy, stop.is_set), stop)


def process(job: JobRow, worker_id: uuid.UUID, store: BlobStore, policy: MediaPolicy, stop: StopSignal) -> None:
    """Prepare the job's input and hand the job over (``HandedOver``). Raises
    ``MediaRefused`` for a refused file, ``StopRequested`` when stopped, anything else
    for a failure worth another attempt."""
    tenant = TenantContext(job.tenant_id)
    blobs = store.for_tenant(tenant)
    with begin(tenant) as conn:
        source = input_file(conn, tenant, job)
    if (done := _already_prepared(job, worker_id, source)) is not None:
        raise done
    if (source.bytes or 0) > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    stop.check()
    set_stage(tenant, job, worker_id, PREPARING, {"file_id": str(source.id)})
    with job_scratch(store.scratch_dir, job.id) as work:
        _check_room(work, source.bytes or 0, policy)
        _copy_in(blobs, source, work / "input", policy.max_input_bytes, stop)
        prepared = _prepare(job, source, work, policy, stop)
        stop.check()
        stored = _store(blobs, prepared)
        try:
            outcome, reused = _record(job, worker_id, prepared, stored, policy)
        except BaseException as exc:
            if not commit_outcome_unknown(exc):
                remove_quietly(blobs, stored.key)
            raise
        if reused:
            remove_quietly(blobs, stored.key)  # another job's copy holds the same audio
    log.info("Job %s prepared (%s ms of audio)", job.id, prepared.output.duration_ms)
    if prepared.output.duration_ms:
        metrics.MEDIA_SECONDS.labels("prepare", metrics.tenant(job.tenant_id)).inc(prepared.output.duration_ms / 1000)
    raise outcome
