"""Operations by transcript segment (``segment_ids`` with ``transcript_id``, added in 0.3.0):
their ranges, taken from the service's transcript when the edit is submitted.

A transcript's times are on the timeline its document names (``source.timeline.file_id``);
only a transcript on the edited file's timeline is accepted, so its segment times are
ranges of that file. One that an edit with ``channels: split`` re-timed names the first output and
is accepted for the others too: they share the timeline (``store.repos.jobs.timeline_files``).
The transcript must be the tenant's and still hold its content. Each segment ``id`` (its
position) becomes the range ``start_ms`` to ``end_ms`` with the
operation's action; ``pad_ms`` and the range rules then apply as to any range. The job
stores the ranges (``request.edit.operations``) and the operations as given
(``request.edit.segments``), never transcript text.

Every problem is a 422 ``invalid_params`` naming the operation: an unknown or deleted
transcript, one on another file's timeline, a segment id it does not have, more than
``core.edits.MAX_OPERATIONS`` ranges in all; ranges that overlap ranges of another action
are ``invalid_ranges``. A transcript too large to read for a view
(``TRANSCRIPT_RENDER_MAX_MB``) is 413 ``too_large``; reading one takes a render slot of the
tenant (``TRANSCRIPT_RENDERS_PER_TENANT``, 503 ``busy`` beyond them). An unknown file is 404
before any transcript is read.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.v1.errors import ApiError, invalid_params, not_found
from specivo_speech.api.v1.services.conversions import field_error
from specivo_speech.api.v1.services.transcripts import RENDERS, check_size
from specivo_speech.blob.base import BlobNotFound, BlobStore, TenantBlobs
from specivo_speech.core import edits
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files, jobs, transcripts
from specivo_speech.store.rows import TranscriptRow
from specivo_speech.transcript import storage


def _refused(ref: edits.SegmentRef, message: str, part: str = "transcript_id") -> ApiError:
    return invalid_params([field_error(f"operations[{ref.index}].{part}", message)])


@dataclass(frozen=True)
class _Times:
    """What an edit needs of a transcript: its timeline and its segments' times."""

    file_id: str | None
    segments: dict[int, tuple[int, int]]


def _times(blobs: TenantBlobs, key: str) -> _Times:
    """Read in a blob I/O thread: the timeline and each segment's start and end, no text."""
    document: dict[str, Any] = storage.decode(blobs.read_bytes(key))
    timeline = ((document.get("source") or {}).get("timeline") or {}).get("file_id")
    found: dict[int, tuple[int, int]] = {}
    for segment in document.get("segments") or []:
        found[int(segment["id"])] = (int(segment["start_ms"]), int(segment["end_ms"]))
    return _Times(str(timeline) if timeline else None, found)


@dataclass(frozen=True)
class _Found:
    row: TranscriptRow
    files: tuple[uuid.UUID, ...]  # on its timeline, as the job that made it says


def _rows(conn: Connection, tenant: TenantContext, refs: Sequence[edits.SegmentRef]) -> dict[str, _Found | None]:
    found: dict[str, _Found | None] = {}
    for ref in refs:
        if ref.transcript_id not in found:
            row = transcripts.get(conn, tenant, uuid.UUID(ref.transcript_id))
            same = jobs.timeline_files(conn, tenant, row.id, row.job_id) if row is not None else ()
            found[ref.transcript_id] = _Found(row, same) if row is not None else None
    return found


@dataclass(frozen=True)
class Source:
    """Where the transcripts are read: the tenant, the blob store, the size limit."""

    tenant: TenantContext
    store: BlobStore
    settings: Settings


async def _load(source: Source, ref: edits.SegmentRef, found: _Found | None, file_id: uuid.UUID) -> _Times:
    if found is None:
        raise _refused(ref, "No such transcript.")
    row = found.row
    if row.deleted_at is not None:
        raise _refused(ref, "The transcript was deleted.")
    settings = source.settings
    check_size(row, settings)
    try:
        # Parsing a stored transcript takes a render slot, as a view or an export does.
        async with RENDERS.slot(source.tenant, settings.transcript_renders_per_tenant, settings.render_slots()):
            times = await blob_io(_times, source.store.for_tenant(source.tenant), row.blob_key)
    except BlobNotFound:
        raise _refused(ref, "The transcript was deleted.") from None
    same = [str(f) for f in found.files]
    if times.file_id != str(file_id) and not (times.file_id in same and str(file_id) in same):
        raise _refused(ref, "The transcript is not on this file's timeline (`source.timeline.file_id`).")
    return times


async def resolve(source: Source, file_id: uuid.UUID, options: edits.EditOptions) -> edits.EditOptions:
    """``options`` with the ranges of its segment operations; unchanged without any. A
    problem of a transcript is raised as its ``ApiError``; one of the ranges in all as
    ``edits.InvalidEdit`` (``InvalidRanges``)."""
    if not options.segments:
        return options
    async with abegin(source.tenant) as conn:
        if await conn.run_sync(files.get, source.tenant, file_id) is None:
            raise not_found("file")  # before any transcript is read
        rows = await conn.run_sync(_rows, source.tenant, options.segments)
    loaded: dict[str, _Times] = {}
    resolved: list[tuple[edits.SegmentRef, int, edits.Range]] = []
    for ref in options.segments:
        if ref.transcript_id not in loaded:
            loaded[ref.transcript_id] = await _load(source, ref, rows[ref.transcript_id], file_id)
        times = loaded[ref.transcript_id].segments
        missing = [i for i in ref.segment_ids if i not in times]
        if missing:
            raise _refused(ref, f"The transcript has no segment {missing[0]}.", "segment_ids")
        resolved += [
            (ref, i, edits.Range(*times[i], ref.action, ref.index, from_segments=True)) for i in ref.segment_ids
        ]
    return edits.with_ranges(options, resolved)  # ``InvalidEdit`` / ``InvalidRanges``: the caller's 422
