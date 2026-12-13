"""The ``prepare`` stage of a transcription job, run by a worker of the ``media`` pool.

A transcription job starts in the ``media`` pool unless its input already has
recognition audio. The media worker copies the input into a scratch directory of the
job's own, probes it, converts it with the ``recognition`` preset and checks the
output (``media.prepare``), stores the audio as a derived file of the input (role
``recognition``, under the tenant's keys) and the probe on the input's row, and hands
the job over to the inference pool of its plan (``core.pools.planned``), all in one
transaction. A media worker never loads a model; an inference worker never starts
ffmpeg. The tools see only the job's scratch directory (``media.launcher``): this worker
copies the input in and the output out.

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
  recognition audio itself): the job is handed over without any work, its length taken
  from that audio and checked against the audio quotas (a refusal keeps that length on the
  job, so a retry is refused before any work while the quota is full); when another
  job stored its copy while this one was converting, this job uses that copy and
  removes its own (one live copy per file: ``uq_files_recognition_copy``);
- the input was deleted meanwhile: ``source_missing``, and the converted audio is not
  kept (the input is locked ``FOR UPDATE`` while the copy is recorded).
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from sqlalchemy import Connection

from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import metrics, pools, quotas
from specivo_speech.core.conversions import KnownMedia
from specivo_speech.core.errors import MediaRefused, SourceMissing
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.convert import tolerance_ms
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import Prepared, prepare_recognition
from specivo_speech.media.room import require_room
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import consumption, files, job_events, jobs, tenants
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.media_steps import StoredOutput, copy_in, run_tools, store_output
from specivo_speech.workers.steps import (
    HandedOver,
    LostClaim,
    hand_over,
    input_file,
    job_scratch,
    remove_quietly,
    set_stage,
)
from specivo_speech.workers.supervisor import StopSignal

_copy_in = copy_in  # a module name of its own: tests replace it

log = logging.getLogger("daemon.media")

# ``speech_media_seconds_total{type}`` of a prepared upload.
PREPARE = "prepare"

PREPARING = "preparing"

_HOUR_MS = 3_600_000


def _store(blobs: TenantBlobs, prepared: Prepared) -> StoredOutput:
    return store_output(blobs, prepared.path)


def _over_audio_quota(conn: Connection, tenant: TenantContext, policy: MediaPolicy, queued_ms: int) -> bool:
    """With the job's probed audio recorded: the tenant's batch audio of the UTC day or
    month (usage plus every open job) is past its quota, or ``queued_ms`` (0: not asked) more
    in the queue is past ``max_queued_audio_hours``. The submit counted an estimate
    from the size; a low bit rate holds more than it, so the real length is checked here.
    The tenant's row is locked by the caller."""
    own = tenants.get_own(conn, tenant, lock=True)
    held = own.quotas if own else None
    found = consumption.open_jobs(conn, tenant)
    hours = quotas.limit(held, quotas.MAX_QUEUED_AUDIO_HOURS, policy)
    if hours and queued_ms and found.queued_audio_ms + queued_ms > hours * _HOUR_MS:
        return True
    for name, period in ((quotas.AUDIO_HOURS_PER_DAY, "day"), (quotas.AUDIO_HOURS_PER_MONTH, "month")):
        hours = quotas.limit(held, name, policy)
        if hours and consumption.used_audio_ms(conn, tenant, period) + found.open_audio_ms > hours * _HOUR_MS:
            return True
    return False


def _count_audio(
    conn: Connection, job: JobRow, worker_id: uuid.UUID, duration_ms: int | None, policy: MediaPolicy
) -> bool:
    """The job's real length takes the place of what the submit knew, for every limit and
    figure that counts queued audio from now on. False when the tenant's quotas have no room
    for it: the caller commits that length, so the next submit or retry is refused at once, and
    then fails the job with ``quota_exceeded``. The caller locked the tenant's row.

    The queue is checked only for a job that is longer than the submit counted. This one is
    running, so others may have filled the queue in the meantime: the few milliseconds that an
    encoder adds must not fail it."""
    if duration_ms is None:
        return True
    tenant = TenantContext(job.tenant_id)
    if not jobs.set_audio_ms(conn, tenant, job.id, worker_id=worker_id, audio_ms=duration_ms):
        raise LostClaim(str(job.id))
    counted = job.audio_ms or 0
    grew = duration_ms > counted + tolerance_ms(counted)
    return not _over_audio_quota(conn, tenant, policy, duration_ms if grew else 0)


def _record(
    job: JobRow, worker_id: uuid.UUID, prepared: Prepared, stored: StoredOutput, policy: MediaPolicy
) -> tuple[HandedOver, bool] | None:
    """One transaction: the probe on the input, the derived file, the event, and the
    hand-over to the inference pool; the outcome, and whether an existing copy was used.
    The input is locked (``FOR UPDATE``: against a delete, and against another job of
    the same file recording at the same time, which waits here and then sees this
    copy) and must still be ``ready``. When another job stored the file's recognition
    audio meanwhile, that copy is used and ``stored`` is not recorded (the caller
    removes it). Rolled back when the job is no longer ours. None when the audio takes the
    tenant past an audio quota: only the length is recorded, on the job and on the input. The
    tenant's row is locked first (tenant, then file: the order of every submit)."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        tenants.get_own(conn, tenant, lock=True)
        source = files.get(conn, tenant, job.input_file_id, lock="update") if job.input_file_id else None
        if source is None or source.status != "ready":
            raise SourceMissing("the job's input file was deleted while it was prepared")
        files.set_media(conn, tenant, source.id, prepared.source.to_json())
        if not _count_audio(conn, job, worker_id, prepared.output.duration_ms, policy):
            return None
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
        job_events.add(
            conn,
            tenant,
            job.id,
            "prepared",
            {"file_id": str(copy_id), "duration_ms": prepared.output.duration_ms},
        )
        return hand_over(conn, job, worker_id, pools.planned(job.plan)), existing is not None


def _already_prepared(job: JobRow, worker_id: uuid.UUID, source: FileRow, policy: MediaPolicy) -> HandedOver | None:
    """The job's input has recognition audio already: hand the job over as it is, with that
    audio's length. The submit may have known only what the file's header claims, so the
    quotas are checked here as for the job that prepared it (``_record``)."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        tenants.get_own(conn, tenant, lock=True)
        copy = source if source.role == "recognition" else files.recognition_copy(conn, tenant, source.id)
        if copy is None:
            return None
        if _count_audio(conn, job, worker_id, KnownMedia.of_json(copy.media).duration_ms, policy):
            return hand_over(conn, job, worker_id, pools.planned(job.plan))
    raise MediaRefused("quota_exceeded")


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
    if (done := _already_prepared(job, worker_id, source, policy)) is not None:
        raise done
    if (source.bytes or 0) > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    stop.check()
    set_stage(tenant, job, worker_id, PREPARING, {"file_id": str(source.id)})
    with job_scratch(store.scratch_dir, job.id) as work:
        require_room(work, source.bytes or 0, "the file")  # the recognition audio: ``media.presets``, once probed
        _copy_in(blobs, source, work / "input", policy.max_input_bytes, stop)
        prepared = _prepare(job, source, work, policy, stop)
        stop.check()
        stored = _store(blobs, prepared)
        try:
            recorded = _record(job, worker_id, prepared, stored, policy)
            if recorded is None:  # after the commit: the length is kept
                raise MediaRefused("quota_exceeded")
        except BaseException as exc:
            if not commit_outcome_unknown(exc):
                remove_quietly(blobs, stored.key)
            raise
        outcome, reused = recorded
        if reused:
            remove_quietly(blobs, stored.key)  # another job's copy holds the same audio
    log.info("Job %s prepared (%s ms of audio)", job.id, prepared.output.duration_ms)
    if prepared.output.duration_ms:
        metrics.MEDIA_SECONDS.labels(PREPARE, metrics.tenant(job.tenant_id)).inc(prepared.output.duration_ms / 1000)
    raise outcome
