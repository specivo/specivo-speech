"""Read a transcript: the stored document, a view of it (no words, a time range), or an
export (WebVTT, SubRip, plain text).

The whole JSON document is streamed from the store, decompressed on the way, with its
length announced. Everything else is rendered: the stored document is parsed and
filtered or exported in the blob I/O threads. Renders are bounded (the security note
on transcript views): a tenant has at most ``TRANSCRIPT_RENDERS_PER_TENANT`` in
progress per API process and all tenants together a quarter of ``BLOB_IO_THREADS`` (one
more: 503 ``busy``, ``Retry-After: 1``; a request that goes away keeps its slot until its
render is done); a transcript larger than ``TRANSCRIPT_RENDER_MAX_MB`` is not rendered
(413 ``too_large``); and a rendering
is kept in a bounded in-memory cache (``TRANSCRIPT_RENDER_CACHE_MB``), so repeating a
request costs no render. A cached rendering is used only after the transcript's row was
found for the tenant.

A deleted transcript (added in 0.2.0: by retention, or by ``DELETE /v1/transcripts/{id}``)
keeps its row as a tombstone: reading it answers 410 ``transcript_expired`` or
``transcript_deleted``. Deleting goes through ``store.repos.deletions`` with a receipt.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, BinaryIO

from sqlalchemy import Connection

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.tenant_slots import TenantSlots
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
from specivo_speech.api.v1.services import audit_trail
from specivo_speech.api.v1.services.render_cache import RenderCache
from specivo_speech.blob.base import BlobNotFound, BlobStore, TenantBlobs
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import deletions, jobs, transcripts
from specivo_speech.store.repos.audit import Action
from specivo_speech.store.rows import TranscriptRow
from specivo_speech.transcript import storage, v1
from specivo_speech.transcript.export import EXPORTS, Options, View

JSON_TYPE = "application/json"
# The job's state while it may still get a transcript: retry after this many seconds.
_POLL_SECS = 5
_RENDER_RETRY_SECS = 1


def _renders_busy() -> ApiError:
    return retry_later(503, ErrorCode.BUSY, "Too many transcript renders in progress; retry later.", _RENDER_RETRY_SECS)


RENDERS = TenantSlots(_renders_busy)
CACHE = RenderCache()


@dataclass(frozen=True)
class Document:
    """A transcript to send: a stream of the JSON (closed when sent), or rendered bytes."""

    media_type: str = JSON_TYPE
    stream: BinaryIO | None = None
    size: int | None = None
    content: bytes = b""


def _check(query: TranscriptQuery) -> None:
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
    return _live(row)


def _by_id(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID) -> TranscriptRow:
    row = transcripts.get(conn, tenant, transcript_id)
    if row is None:
        raise not_found("transcript")
    return _live(row)


def _live(row: TranscriptRow) -> TranscriptRow:
    """The row of a transcript that still has its content; 410 for a tombstone."""
    if row.deleted_at is None:
        return row
    if row.deleted_by == "expiry":
        raise ApiError(410, ErrorCode.TRANSCRIPT_EXPIRED, "The transcript was deleted by retention.")
    raise ApiError(410, ErrorCode.TRANSCRIPT_DELETED, "The transcript was deleted.")


def _delete(
    conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID, key_id: uuid.UUID | None
) -> deletions.Deletion:
    if transcripts.get(conn, tenant, transcript_id) is None:
        raise not_found("transcript")
    deletion = deletions.delete_transcripts(conn, tenant, [transcript_id], deletions.Asked("api", key_id=key_id))
    if deletion.receipt_id is not None:
        audit_trail.record(
            conn, Action.TRANSCRIPT_DELETED, tenant, ("transcript", transcript_id), receipt_id=deletion.receipt_id
        )
    return deletion


async def delete(
    tenant: TenantContext, transcript_id: uuid.UUID, store: BlobStore, key_id: uuid.UUID | None = None
) -> uuid.UUID | None:
    """Delete the transcript's content now (its row stays as a tombstone); the receipt's
    id (None: it was deleted already). 404 when unknown."""
    from specivo_speech.api.v1.services.files import remove_blobs

    async with abegin(tenant) as conn:
        deletion = await conn.run_sync(_delete, tenant, transcript_id, key_id)
    await remove_blobs(tenant, store, deletion)
    CACHE.drop(transcript_id)
    return deletion.receipt_id


@dataclass(frozen=True)
class Reading:
    """Who reads, where from, and with which limits."""

    tenant: TenantContext
    store: BlobStore
    settings: Settings


async def of_job(reading: Reading, job_id: uuid.UUID, query: TranscriptQuery) -> Document:
    _check(query)
    async with abegin(reading.tenant) as conn:
        row = await conn.run_sync(_for_job, reading.tenant, job_id)
    return await _read(reading, row, query)


async def by_id(reading: Reading, transcript_id: uuid.UUID, query: TranscriptQuery) -> Document:
    _check(query)
    async with abegin(reading.tenant) as conn:
        row = await conn.run_sync(_by_id, reading.tenant, transcript_id)
    return await _read(reading, row, query)


async def _read(reading: Reading, row: TranscriptRow, query: TranscriptQuery) -> Document:
    blobs, settings = reading.store.for_tenant(reading.tenant), reading.settings
    media_type = JSON_TYPE if query.format == TranscriptFormat.JSON else EXPORTS[query.format].media_type
    try:
        if _whole_json(query):
            stream = await blob_io(_json_stream, blobs, row.blob_key)
            return Document(stream=stream, size=row.json_bytes)
        key = (row.id, row.sha256, _options_key(query))
        content = CACHE.get(key)
        if content is None:
            _check_size(row, settings)
            content = await _render_bounded(reading, blobs, row, query)
            CACHE.put(key, content, settings.transcript_render_cache_mb * 1024 * 1024)
        return Document(media_type=media_type, content=content)
    except BlobNotFound:
        raise not_found("transcript") from None


# The options each format's output depends on (the rest would only split the cache).
_OPTIONS: dict[TranscriptFormat, tuple[str, ...]] = {
    TranscriptFormat.JSON: ("words", "from_ms", "to_ms"),
    TranscriptFormat.VTT: ("from_ms", "to_ms", "speakers", "max_cue_ms", "max_line_chars"),
    TranscriptFormat.SRT: ("from_ms", "to_ms", "speakers", "max_cue_ms", "max_line_chars"),
    TranscriptFormat.TXT: ("from_ms", "to_ms", "speakers", "timestamps"),
}


def _options_key(query: TranscriptQuery) -> tuple[Any, ...]:
    return (str(query.format), *(getattr(query, name) for name in _OPTIONS[query.format]))


def _check_size(row: TranscriptRow, settings: Settings) -> None:
    limit = settings.transcript_render_max_mb * 1024 * 1024
    if row.json_bytes > limit:
        raise ApiError(
            413,
            ErrorCode.TOO_LARGE,
            "The transcript is too large to render a view or export; read the whole JSON document.",
            details={"max_bytes": limit},
        )


async def _render_bounded(reading: Reading, blobs: TenantBlobs, row: TranscriptRow, query: TranscriptQuery) -> bytes:
    """The render within the tenant's and the process's render slots. A request that goes
    away keeps its slot until the render's thread is done (a thread cannot be stopped)."""
    settings = reading.settings
    async with RENDERS.slot(reading.tenant, settings.transcript_renders_per_tenant, settings.render_slots()):
        running = asyncio.ensure_future(blob_io(render, blobs, row.blob_key, query))
        try:
            return await asyncio.shield(running)
        except asyncio.CancelledError:
            await asyncio.wait({running})
            raise


def _whole_json(query: TranscriptQuery) -> bool:
    return query.format == TranscriptFormat.JSON and query.words and query.from_ms is None and query.to_ms is None


def _json_stream(blobs: TenantBlobs, key: str) -> BinaryIO:
    return storage.json_reader(blobs.open(key))


def render(blobs: TenantBlobs, key: str, query: TranscriptQuery) -> bytes:
    """The view or export of the stored document (in a blob I/O thread)."""
    document: dict[str, Any] = storage.decode(blobs.read_bytes(key))
    document["segments"] = [s for s in document.get("segments") or [] if _inside(s, query)]
    if query.format == TranscriptFormat.JSON:
        if not query.words:
            document["segments"] = [{**s, "words": None} for s in document["segments"]]
        return storage.canonical_json(document)
    options = Options(
        speakers=query.speakers,
        timestamps=query.timestamps,
        max_cue_ms=query.max_cue_ms,
        max_line_chars=query.max_line_chars,
    )
    if query.format == TranscriptFormat.TXT:  # paragraphs need no words: do not parse them
        document["segments"] = [{**s, "words": None} for s in document["segments"]]
    view = View(
        segments=[v1.Segment.model_validate(s) for s in document["segments"]],
        speakers=[v1.Speaker.model_validate(s) for s in document.get("speakers") or []],
    )
    return EXPORTS[query.format].render(view, options).encode("utf-8")


def _inside(segment: dict[str, Any], query: TranscriptQuery) -> bool:
    """The segment intersects [from_ms, to_ms)."""
    start, end = segment.get("start_ms", 0), segment.get("end_ms", 0)
    if query.from_ms is not None and end <= query.from_ms:
        return False
    return query.to_ms is None or start < query.to_ms
