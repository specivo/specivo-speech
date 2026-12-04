"""``GET /v1/transcripts/{id}``: a transcript as format version 1 JSON (exports come later)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from specivo_speech.api.blobs import Blobs, blob_io, chunks
from specivo_speech.api.v1.routers._contract import READ, route
from specivo_speech.api.v1.schemas.transcripts import TranscriptQuery
from specivo_speech.api.v1.security import Reader
from specivo_speech.api.v1.services import transcripts
from specivo_speech.transcript.v1 import Transcript

router = APIRouter(prefix="/transcripts", tags=["transcripts"])

TranscriptOptions = Annotated[TranscriptQuery, Query()]

TRANSCRIPT_200 = {
    "description": "The transcript: the canonical document (format version 1), `application/json`. The exports "
    "(`text/vtt`, `application/x-subrip`, `text/plain`, UTF-8) are not served by this release.",
    "content": {
        "text/vtt": {"schema": {"type": "string"}},
        "application/x-subrip": {"schema": {"type": "string"}},
        "text/plain": {"schema": {"type": "string"}},
    },
}

TRANSCRIPT_422 = ("invalid_params", "format_unavailable")


def send(document: transcripts.Document) -> Response:
    """The document as JSON: streamed from the store as it is, or the rendered view."""
    if document.stream is None:
        return Response(document.content, media_type="application/json")
    headers = {"Content-Length": str(document.size)} if document.size is not None else None
    # The stream is closed by the generator; the task covers a response never started.
    task = BackgroundTask(blob_io, document.stream.close)
    return StreamingResponse(chunks(document.stream), media_type="application/json", headers=headers, background=task)


@router.get(
    "/{transcript_id}",
    response_model=Transcript,
    summary="Get a transcript",
    **route(scope=READ, errors={404: (), 422: TRANSCRIPT_422}, extra_responses={200: TRANSCRIPT_200}, query=True),
)
async def get_transcript(
    principal: Reader, store: Blobs, transcript_id: uuid.UUID, options: TranscriptOptions
) -> Response:
    """This release serves `format=json` (the default); `vtt`, `srt` and `txt` answer 422
    `format_unavailable`."""
    return send(await transcripts.by_id(principal.tenant, transcript_id, options, store))
