"""Read a transcript: the stored document as it is, or a view of it (no words, a time range).

This release serves ``format=json`` only; ``vtt``, ``srt`` and ``txt`` answer 422
``format_unavailable`` until the exports are built. The stored document is sent as it
is when no view is asked for; otherwise it is parsed and filtered in a blob I/O thread.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, BinaryIO

from sqlalchemy import Connection

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.v1.errors import (
    ApiError,
    ErrorCode,
    FieldCode,
    FieldError,
    invalid_params,
    not_found,
    retry_later,
)
from specivo_speech.api.v1.schemas.jobs import JobStatus
from specivo_speech.api.v1.schemas.transcripts import TranscriptFormat, TranscriptQuery
from specivo_speech.blob.base import BlobNotFound, BlobStore, TenantBlobs
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import jobs, transcripts
from specivo_speech.store.rows import TranscriptRow

SERVED_FORMATS = (TranscriptFormat.JSON,)
# The job's state while it may still get a transcript: retry after this many seconds.
_POLL_SECS = 5


@dataclass(frozen=True)
class Document:
    """A transcript to send: a stream of the stored bytes (closed when sent), or bytes."""

    stream: BinaryIO | None = None
    size: int | None = None
    content: bytes = b""


def _check(query: TranscriptQuery) -> None:
    if query.format not in SERVED_FORMATS:
        raise ApiError(
            422,
            ErrorCode.FORMAT_UNAVAILABLE,
            "This release serves format=json only.",
            details={"available": [str(f) for f in SERVED_FORMATS]},
        )
    if query.from_ms is not None and query.to_ms is not None and query.to_ms <= query.from_ms:
        raise invalid_params(
            [FieldError(location="query", field="to_ms", code=FieldCode.OUT_OF_RANGE, message="Must be above from_ms.")]
        )


def _for_job(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> TranscriptRow:
    job = jobs.get(conn, tenant, job_id)
    if job is None:
        raise not_found("job")
    if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
        raise retry_later(409, ErrorCode.TRANSCRIPT_NOT_READY, "The job has not finished yet.", _POLL_SECS)
    transcript_id = (job.result or {}).get("transcript_id") if job.status == JobStatus.SUCCEEDED else None
    row = transcripts.get(conn, tenant, uuid.UUID(transcript_id)) if transcript_id else None
    if row is None:
        raise ApiError(409, ErrorCode.TRANSCRIPT_UNAVAILABLE, f"The job {job.status} without a transcript.")
    return row


def _by_id(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID) -> TranscriptRow:
    row = transcripts.get(conn, tenant, transcript_id)
    if row is None:
        raise not_found("transcript")
    return row


async def of_job(tenant: TenantContext, job_id: uuid.UUID, query: TranscriptQuery, store: BlobStore) -> Document:
    _check(query)
    async with abegin(tenant) as conn:
        row = await conn.run_sync(_for_job, tenant, job_id)
    return await _read(store.for_tenant(tenant), row, query)


async def by_id(tenant: TenantContext, transcript_id: uuid.UUID, query: TranscriptQuery, store: BlobStore) -> Document:
    _check(query)
    async with abegin(tenant) as conn:
        row = await conn.run_sync(_by_id, tenant, transcript_id)
    return await _read(store.for_tenant(tenant), row, query)


async def _read(blobs: TenantBlobs, row: TranscriptRow, query: TranscriptQuery) -> Document:
    try:
        if query.words and query.from_ms is None and query.to_ms is None:
            stream = await blob_io(blobs.open, row.blob_key)
            return Document(stream=stream, size=row.bytes)
        return await blob_io(_view, blobs, row.blob_key, query)
    except BlobNotFound:
        raise not_found("transcript") from None


def _view(blobs: TenantBlobs, key: str, query: TranscriptQuery) -> Document:
    document: dict[str, Any] = json.loads(blobs.read_bytes(key))
    segments = [s for s in document.get("segments") or [] if _inside(s, query)]
    if not query.words:
        segments = [{**s, "words": None} for s in segments]
    document["segments"] = segments
    return Document(content=json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _inside(segment: dict[str, Any], query: TranscriptQuery) -> bool:
    """The segment intersects [from_ms, to_ms)."""
    start, end = segment.get("start_ms", 0), segment.get("end_ms", 0)
    if query.from_ms is not None and end <= query.from_ms:
        return False
    return query.to_ms is None or start < query.to_ms
