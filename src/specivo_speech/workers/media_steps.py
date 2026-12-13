"""Steps every job of the ``media`` pool shares: the input into scratch, the tools'
outcomes, an output into the blob store.

- ``copy_in``: the input's content into the job's scratch directory, a stop request
  ending the copy between chunks; missing content is ``SourceMissing``.
- ``run_tools``: run the job's tool work; a refusal of a crashed tool is logged with
  the file's checksum (a decoder bug the file may exploit), one killed for passing a limit
  is recorded in the audit log (``media.tool_killed``), a tool killed from outside
  is retried once (``ToolKilled``), killed again ``media_failed``; a stop request
  stops the job.
- ``store_output``: a checked output as a new file's blob under the tenant's keys.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, StoredBlob, TenantBlobs
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused, SourceMissing, ToolKilled
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.runner import ToolFailed, ToolStopped
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import audit, job_events
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.media")

_COPY_CHUNK = 1024 * 1024


def copy_in(blobs: TenantBlobs, file: FileRow, target: Path, max_bytes: int, stop: StopSignal) -> None:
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


def run_tools[T](job: JobRow, source: FileRow, work: Callable[[], T], stop: StopSignal) -> T:
    """``work()`` (the job's tool runs), with the outcomes the module docstring lists."""
    try:
        return work()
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
        if exc.limit is not None:
            _audit_killed(job, exc.limit)
        raise
    except ToolFailed as exc:  # ``signal``: killed from outside
        if killed_last_time(job):
            raise MediaRefused("media_failed", "a tool was killed again") from exc
        raise ToolKilled("a media tool was killed from outside") from exc


def _audit_killed(job: JobRow, limit: str) -> None:
    """The audit row of a tool killed for passing ``limit``. A row that cannot be written is
    logged: the job's outcome is the refusal either way."""
    tenant = TenantContext(job.tenant_id)
    try:
        with begin(tenant) as conn:
            audit.record_tool_killed(conn, tenant, job.id, limit)
    except Exception as exc:
        log.warning("Job %s: no audit row for a killed media tool: %s", job.id, safe_error(exc))


def killed_last_time(job: JobRow) -> bool:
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


@dataclass(frozen=True)
class StoredOutput:
    file_id: uuid.UUID
    key: str
    blob: StoredBlob


def store_output(blobs: TenantBlobs, path: Path, file_id: uuid.UUID | None = None) -> StoredOutput:
    """``path`` as the content of a new file (its id made here when not given)."""
    file_id = file_id or new_id()
    key = blob_keys.file_content(blobs.tenant, file_id)
    with path.open("rb") as content:
        stored = blobs.put(key, content)
    return StoredOutput(file_id, key, stored)
