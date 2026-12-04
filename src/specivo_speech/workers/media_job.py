"""The ``prepare`` stage of a transcription job, run by a worker of the ``media`` pool.

A transcription job starts in the ``media`` pool unless its input already has
recognition audio. The media worker copies the input into a scratch directory of the
job's own, probes it, converts it with the ``recognition`` preset and checks the
output (``media.prepare``), stores the audio as a derived file of the input (role
``recognition``, under the tenant's keys) and the probe on the input's row, and hands
the job over to the ``inference`` pool, all in one transaction. A media worker never
loads a model; an inference worker never starts ffmpeg.

A refusal (no audio, a playlist, too long, unreadable, ...) fails the job at once with
its fixed code and leaves nothing behind. A stop request (lost lease, cancel, shutdown)
kills the running tool and stops the job at once.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, BlobStore, StoredBlob, TenantBlobs
from specivo_speech.core.errors import MediaRefused, SourceMissing
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import Prepared, prepare_recognition
from specivo_speech.media.runner import ToolStopped
from specivo_speech.queue import claims
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import files, job_events
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.steps import HandedOver, LostClaim, input_file, remove_quietly, set_stage
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.media")

MEDIA_POOL = "media"
INFERENCE_POOL = "inference"
PREPARING = "preparing"

_COPY_CHUNK = 1024 * 1024


@contextmanager
def job_scratch(base: Path | None, job_id: uuid.UUID) -> Generator[Path]:
    """A directory of the job's own inside the daemon's scratch directory (mode 0700),
    removed with everything in it on every way out."""
    directory = Path(tempfile.mkdtemp(prefix=f"job-{job_id}-", dir=base))
    try:
        yield directory.resolve()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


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


def _store(blobs: TenantBlobs, prepared: Prepared) -> tuple[uuid.UUID, str, StoredBlob]:
    file_id = new_id()
    key = blob_keys.file_content(blobs.tenant, file_id)
    with prepared.path.open("rb") as content:
        stored = blobs.put(key, content)
    return file_id, key, stored


def _record(
    job: JobRow, worker_id: uuid.UUID, source: FileRow, prepared: Prepared, stored_as: tuple[uuid.UUID, str, StoredBlob]
) -> None:
    """One transaction: the probe on the input, the derived file, the event, and the
    hand-over to the inference pool (rolled back when the job is no longer ours)."""
    file_id, key, stored = stored_as
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        files.set_media(conn, tenant, source.id, prepared.source.to_json())
        files.create_derived(
            conn,
            tenant,
            files.NewDerivedFile(
                id=file_id,
                derived_from_id=source.id,
                role="recognition",
                blob_key=key,
                size=stored.size,
                sha256=stored.sha256,
                media=prepared.output.to_json(),
            ),
        )
        job_events.add(
            conn, tenant, job.id, "prepared", {"file_id": str(file_id), "duration_ms": prepared.output.duration_ms}
        )
        if not claims.hand_over(job, worker_id, INFERENCE_POOL, conn):
            raise LostClaim(str(job.id))


def process(job: JobRow, worker_id: uuid.UUID, store: BlobStore, policy: MediaPolicy, stop: StopSignal) -> None:
    """Prepare the job's input and hand the job over (``HandedOver``). Raises
    ``MediaRefused`` for a refused file, ``StopRequested`` when stopped, anything else
    for a failure worth another attempt."""
    tenant = TenantContext(job.tenant_id)
    blobs = store.for_tenant(tenant)
    with begin(tenant) as conn:
        source = input_file(conn, tenant, job)
    if (source.bytes or 0) > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    stop.check()
    set_stage(tenant, job, worker_id, PREPARING, {"file_id": str(source.id)})
    with job_scratch(store.scratch_dir, job.id) as work:
        _copy_in(blobs, source, work / "input", policy.max_input_bytes, stop)
        try:
            prepared = prepare_recognition(work / "input", work, policy, stop.is_set)
        except ToolStopped:
            stop.check()
            raise
        stop.check()
        stored_as = _store(blobs, prepared)
        try:
            _record(job, worker_id, source, prepared, stored_as)
        except BaseException as exc:
            if not commit_outcome_unknown(exc):
                remove_quietly(blobs, stored_as[1])
            raise
    log.info("Job %s prepared (%s ms of audio)", job.id, prepared.output.duration_ms)
    raise HandedOver(INFERENCE_POOL)
