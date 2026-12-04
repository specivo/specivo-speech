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
import tempfile
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, BlobStore, StoredBlob, TenantBlobs
from specivo_speech.core import pools
from specivo_speech.core.errors import MediaRefused, SourceMissing, ToolKilled
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import Prepared, prepare_recognition
from specivo_speech.media.presets import RECOGNITION
from specivo_speech.media.runner import ToolFailed, ToolStopped
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import files, job_events
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.steps import HandedOver, hand_over, input_file, remove_quietly, set_stage
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.media")

PREPARING = "preparing"

_COPY_CHUNK = 1024 * 1024
# Room the scratch directory keeps free besides the input and the output.
_SCRATCH_SLACK_BYTES = 64 * 1024 * 1024


class ScratchFull(RuntimeError):
    """Not enough room in the scratch directory for this file now (retried later)."""


@contextmanager
def job_scratch(base: Path | None, job_id: uuid.UUID) -> Generator[Path]:
    """A directory of the job's own inside the daemon's scratch directory (mode 0700),
    removed with everything in it on every way out. The base is created when missing
    (a stale-directory sweep of another daemon may have removed it)."""
    if base is not None:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = Path(tempfile.mkdtemp(prefix=f"job-{job_id}-", dir=base))
    try:
        yield directory.resolve()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _room_needed(size: int, policy: MediaPolicy) -> int:
    """The input, the largest recognition audio its size can hold, and some slack."""
    longest = min(policy.max_duration_secs, size / (policy.min_bitrate_kbps * 125))
    return size + RECOGNITION.max_output_bytes(longest + 1) + _SCRATCH_SLACK_BYTES


def _check_room(work: Path, size: int, policy: MediaPolicy) -> None:
    free = shutil.disk_usage(work).free
    if free < _room_needed(size, policy):
        raise ScratchFull(f"scratch has {free} bytes free, the file needs {_room_needed(size, policy)}")


def _copy_in(blobs: TenantBlobs, file: FileRow, target: Path, max_bytes: int, stop: StopSignal) -> None:
    """The input's content into ``target``; a stop request ends the copy between chunks."""
    copied = 0
    try:
        with blobs.open(file.blob_key or "") as stream, target.open("wb") as out:
            while chunk := stream.read(_COPY_CHUNK):
                stop.check()
                copied += len(chunk)
                if copied > max_bytes:
                    raise MediaRefused("file_too_large")
                out.write(chunk)
    except BlobNotFound as exc:
        raise SourceMissing(f"source content is missing for file {file.id}") from exc


@dataclass(frozen=True)
class _Stored:
    file_id: uuid.UUID
    key: str
    blob: StoredBlob


def _store(blobs: TenantBlobs, prepared: Prepared) -> _Stored:
    file_id = new_id()
    key = blob_keys.file_content(blobs.tenant, file_id)
    with prepared.path.open("rb") as content:
        stored = blobs.put(key, content)
    return _Stored(file_id, key, stored)


def _record(job: JobRow, worker_id: uuid.UUID, prepared: Prepared, stored: _Stored) -> tuple[HandedOver, bool]:
    """One transaction: the probe on the input, the derived file, the event, and the
    hand-over to the inference pool; the outcome, and whether an existing copy was used.
    The input is locked (``FOR UPDATE``: against a delete, and against another job of
    the same file recording at the same time, which waits here and then sees this
    copy) and must still be ``ready``. When another job stored the file's recognition
    audio meanwhile, that copy is used and ``stored`` is not recorded (the caller
    removes it). Rolled back when the job is no longer ours."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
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
                    expires_at=source.expires_at,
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
    try:
        return prepare_recognition(work / "input", work, policy, stop.is_set)
    except ToolStopped:
        stop.check()
        raise
    except MediaRefused as exc:
        if exc.crashed:
            log.warning(
                "Job %s (tenant %s): a media tool crashed on file %s (sha256 %s): %s",
                job.id,
                job.tenant_id,
                source.id,
                source.sha256,
                exc.detail,
            )
        raise
    except ToolFailed as exc:  # ``signal``: killed from outside
        if _killed_last_time(job):
            raise MediaRefused("media_failed", "a tool was killed again") from exc
        raise ToolKilled("a media tool was killed from outside") from exc


def _killed_last_time(job: JobRow) -> bool:
    """The job's last failed attempt was a tool killed from outside (``ToolKilled``),
    since the last retry request (``retried``: the job starts over)."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        events = job_events.list_for_job(conn, tenant, job.id)
    for event in events:  # newest first
        if event.kind == "retried":
            return False
        if event.kind == "retry_scheduled":
            return (event.data or {}).get("cause") == "tool_killed"
    return False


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
            outcome, reused = _record(job, worker_id, prepared, stored)
        except BaseException as exc:
            if not commit_outcome_unknown(exc):
                remove_quietly(blobs, stored.key)
            raise
        if reused:
            remove_quietly(blobs, stored.key)  # another job's copy holds the same audio
    log.info("Job %s prepared (%s ms of audio)", job.id, prepared.output.duration_ms)
    raise outcome
