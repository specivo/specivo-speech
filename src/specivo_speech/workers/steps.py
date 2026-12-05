"""Steps every kind of job shares: its input file, its stage, its outcomes."""

from __future__ import annotations

import logging
import shutil
import tempfile
import uuid
from collections.abc import Collection, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Connection

from specivo_speech.blob.base import TenantBlobs
from specivo_speech.core.errors import FileInUse, SourceMissing
from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue import claims
from specivo_speech.stages.errors import StageStopped
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import deletions, files, job_events, jobs
from specivo_speech.store.rows import FileRow, JobRow

log = logging.getLogger("daemon.job")


class LostClaim(StageStopped):
    """The job is no longer this worker's: handed to another worker, or deleted. A
    ``StageStopped``, so the stage runner passes it through untouched wherever a
    journal write notices it (the daemon drops the job's result, records no failure)."""


class HandedOver(Exception):  # noqa: N818 (an outcome, not an error)
    """The job's stage is done and the job waits in another pool for its next one
    (``status`` ``queued``), or it ended there because a cancel was requested
    (``cancelled``)."""

    def __init__(self, pool: str, status: str = "queued") -> None:
        super().__init__(pool)
        self.pool = pool
        self.status = status


def hand_over(conn: Connection, job: JobRow, worker_id: uuid.UUID, pool: str) -> HandedOver:
    """Move the job to ``pool`` inside the caller's transaction; the outcome to raise
    once it is committed. ``LostClaim`` when the job is no longer ours."""
    status = claims.hand_over(job, worker_id, pool, conn)
    if status is None:
        raise LostClaim(str(job.id))
    return HandedOver(pool, status)


def input_file(conn: Connection, tenant: TenantContext, job: JobRow) -> FileRow:
    """The job's input, when its content is still there; ``SourceMissing`` otherwise."""
    file = files.get(conn, tenant, job.input_file_id) if job.input_file_id else None
    if file is None or file.status != "ready" or not file.blob_key:
        raise SourceMissing("the job's input file is gone")
    return file


def set_stage(tenant: TenantContext, job: JobRow, worker_id: uuid.UUID, stage: str, data: dict[str, Any]) -> None:
    """Record the stage the job enters (and its event); ``LostClaim`` when not ours."""
    with begin(tenant) as conn:
        if not jobs.set_stage(conn, tenant, job.id, worker_id=worker_id, stage=stage):
            raise LostClaim(str(job.id))
        job_events.add(conn, tenant, job.id, stage, data)


def remove_quietly(blobs: TenantBlobs, key: str) -> None:
    """Best effort: a blob left behind is an orphan the blob sweep removes."""
    try:
        blobs.delete(key)
    except Exception as exc:
        log.warning("Could not remove blob of tenant %s: %s", blobs.tenant.tenant_id, str(exc).strip()[:200])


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


def remove_blobs(blobs: TenantBlobs, keys: list[str]) -> int:
    """Remove these blobs; how many went. One that cannot be removed belongs to no live
    file, so the blob sweep removes it later."""
    removed = 0
    for key in keys:
        try:
            blobs.delete(key)
            removed += 1
        except Exception as exc:
            log.warning("Could not remove blob of tenant %s: %s", blobs.tenant.tenant_id, str(exc).strip()[:200])
    return removed


def release_source(
    blobs: TenantBlobs, job: JobRow, file: FileRow, retention: str, keep: Collection[uuid.UUID] = ()
) -> None:
    """After success: drop the input's content, and what holds the same audio (its
    recognition audio and conversions, except ``keep``: the job's own outputs), when
    the request's retention is ``delete_on_success`` and no other queued or running job
    reads them (the last of them releases it, when its own retention says so). A
    deletion receipt (cause ``retention``) records it.

    The job has succeeded (committed) already: a failure here is logged, never reported
    as the job's failure.
    """
    if retention != "delete_on_success":
        return
    tenant = blobs.tenant
    try:
        with begin(tenant) as conn:
            deletion = deletions.delete_files(
                conn, tenant, [file.id], deletions.Asked("retention", job_id=job.id), keep
            )
        removed = remove_blobs(blobs, deletion.keys)
        if deletion.receipt_id is not None:
            with begin(tenant) as conn:
                deletions.complete(conn, tenant, deletion.receipt_id, removed)
    except FileInUse:
        log.info("Job %s succeeded; its source stays for the other jobs that read it", job.id)
    except Exception as exc:
        log.warning("Job %s succeeded, but its source could not be released: %s", job.id, exc)
