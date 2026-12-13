"""An edit's ``retime_transcript_id``: the input's transcript carried onto the output's
timeline, as a new transcript of the edit job. Added in 0.4.0.

``find`` checks the transcript's row before the tools run, ``carry`` reads and
parses the document once, after them (``transcript.retime`` does the work), and
``still_there`` checks and locks the row in the finishing transaction, which stores the new
one: a transcript deleted at any moment in between fails the job (``transcript_missing``)
and nothing is stored or deleted. Document text is in no message, log line or exception.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import zstandard
from sqlalchemy import Connection

from specivo_speech.blob.base import BlobNotFound, TenantBlobs
from specivo_speech.core import edits
from specivo_speech.core.errors import RetimeFailed, TranscriptMissing
from specivo_speech.core.ids import id_time, new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import jobs, transcripts
from specivo_speech.store.rows import JobRow
from specivo_speech.transcript import storage, v1
from specivo_speech.transcript.retime import NOT_TRIMMED_MESSAGE, Edit, Retimed, read, retime


def still_there(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID) -> transcripts.Source:
    """The transcript, locked until the transaction ends."""
    row = transcripts.source_of_edit(conn, tenant, transcript_id)
    if row is None or row.deleted_at is not None:
        raise TranscriptMissing(str(transcript_id))
    return row


@dataclass(frozen=True)
class Found:
    """The transcript to re-time, and the files on its timeline (``jobs.timeline_files``)."""

    row: transcripts.Source
    files: tuple[uuid.UUID, ...]


def find(conn: Connection, tenant: TenantContext, transcript_id: str | None) -> Found | None:
    """The transcript to re-time (None: the edit asks for none), small enough to parse. The lock
    is let go at once; taking it here makes a database role without the right to mark a
    transcript deleted fail before the tools run, not after them."""
    if transcript_id is None:
        return None
    row = still_there(conn, tenant, uuid.UUID(transcript_id))
    if row.json_bytes > edits.MAX_RETIME_BYTES:
        raise RetimeFailed(f"the transcript is larger than {edits.MAX_RETIME_BYTES} bytes")
    return Found(row, jobs.timeline_files(conn, tenant, row.id, row.job_id))


def carry(blobs: TenantBlobs, old: Found, job: JobRow, edited: tuple[dict[str, Any], uuid.UUID]) -> Retimed:
    """The new document. ``edited``: the edit's time map, and its output; of several, which share
    one timeline, the first."""
    time_map, output_id = edited
    transcript_id = new_id()
    edit = Edit(
        transcript_id=transcript_id,
        job_id=job.id,
        created_at=id_time(transcript_id),
        source_file_id=uuid.UUID(time_map["source_file_id"]),
        output_file_id=output_id,
        time_map=time_map,
        client_ref=job.client_ref,
        metadata=job.metadata,
        same_timeline=old.files,
    )
    try:
        return retime(read(storage.decompress(blobs.read_bytes(old.row.blob_key), edits.MAX_RETIME_BYTES)), edit)
    except BlobNotFound:
        raise TranscriptMissing(str(old.row.id)) from None
    except (ValueError, zstandard.ZstdError) as exc:  # unreadable, too large, another file's
        raise RetimeFailed(f"the transcript cannot be re-timed ({type(exc).__name__})") from None


@dataclass(frozen=True)
class Carried:
    """What the finishing transaction stores and tells."""

    old_id: uuid.UUID
    new: transcripts.NewTranscript
    not_trimmed: list[int]

    def warnings(self) -> list[dict[str, Any]]:
        if not self.not_trimmed:
            return []
        return [
            {
                "code": v1.TEXT_NOT_TRIMMED,
                "message": NOT_TRIMMED_MESSAGE,
                "segments": len(self.not_trimmed),
                "segment_ids": self.not_trimmed,
            }
        ]
