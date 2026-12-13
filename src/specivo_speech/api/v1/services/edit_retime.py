"""An edit's ``retime_transcript_id``, checked at submit (added in 0.4.0).

The transcript must be the tenant's, still hold its content, be on the edited file's timeline
(and of the edited stream: transcriptions read a file's first one), and be small enough to
parse (413 ``too_large``: ``MAX_RETIME_BYTES``, or ``TRANSCRIPT_RENDER_MAX_MB`` when that is
less); every other problem is a 422 ``invalid_params``. The media worker parses the document once and checks it again
(``workers.edit_transcript``); here its timeline comes from the job that made it, so a submit
reads no transcript.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode, invalid_params
from specivo_speech.api.v1.services.conversions import field_error
from specivo_speech.core import edits
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import jobs, transcripts
from specivo_speech.store.rows import TranscriptRow

FIELD = "retime_transcript_id"


def _refused(message: str) -> ApiError:
    return invalid_params([field_error(FIELD, message)])


def timeline_of(conn: Connection, tenant: TenantContext, row: TranscriptRow) -> uuid.UUID | None:
    """The file whose playback the transcript's times match (``source.timeline.file_id``): the
    output of the edit that re-timed it, else the file its job transcribed."""
    job = jobs.get(conn, tenant, row.job_id)
    if job is None:
        return None
    result = job.result or {}
    if result.get("retimed_transcript_id") == str(row.id):
        return uuid.UUID(result["output_file_ids"][0])
    return job.input_file_id


def check(
    conn: Connection, tenant: TenantContext, options: edits.EditOptions, file_id: uuid.UUID, settings: Settings
) -> None:
    """In the submit's transaction, once the file is known to be readable."""
    if options.retime_transcript_id is None:
        return
    if options.stream:
        raise _refused("Transcripts are of a file's first audio stream; this edit is of another one (`stream`).")
    row = transcripts.get(conn, tenant, uuid.UUID(options.retime_transcript_id))
    if row is None:
        raise _refused("No such transcript.")
    if row.deleted_at is not None:
        raise _refused("The transcript was deleted.")
    if timeline_of(conn, tenant, row) != file_id:
        raise _refused("The transcript is not on this file's timeline (`source.timeline.file_id`).")
    limit = min(edits.MAX_RETIME_BYTES, settings.transcript_render_max_mb * 1024 * 1024)
    if row.json_bytes > limit:
        raise ApiError(
            413, ErrorCode.TOO_LARGE, "The transcript is too large to re-time.", details={"max_bytes": limit}
        )
