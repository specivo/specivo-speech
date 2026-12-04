"""``GET /v1/transcripts/{id}``: a transcript as format version 1 JSON, or exported as WebVTT,
SubRip or plain text."""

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
from specivo_speech.api.v1.settings import ApiSettings
from specivo_speech.transcript.v1 import Transcript

router = APIRouter(prefix="/transcripts", tags=["transcripts"])

TranscriptOptions = Annotated[TranscriptQuery, Query()]

TRANSCRIPT_200 = {
    "description": "The transcript: the canonical document (format version 1, `application/json`; its JSON "
    "Schema is `schemas/speech-transcript-1.json` in the repository), or with `format=vtt|srt|txt` an export "
    "(`text/vtt`, `application/x-subrip`, `text/plain`; UTF-8).",
    "content": {
        "text/vtt": {"schema": {"type": "string"}},
        "application/x-subrip": {"schema": {"type": "string"}},
        "text/plain": {"schema": {"type": "string"}},
    },
}

TRANSCRIPT_422 = ("invalid_params",)
# A view or export: the transcript is too large to render; too many renders in progress.
TRANSCRIPT_RENDER_ERRORS = {413: ("too_large",), 503: ("busy",)}


def send(document: transcripts.Document) -> Response:
    """The whole JSON document streamed from the store, or a rendered view or export."""
    if document.stream is None:
        return Response(document.content, media_type=document.media_type)
    headers = {"Content-Length": str(document.size)} if document.size is not None else None
    # The stream is closed by the generator; the task covers a response never started.
    task = BackgroundTask(blob_io, document.stream.close)
    return StreamingResponse(chunks(document.stream), media_type="application/json", headers=headers, background=task)


@router.get(
    "/{transcript_id}",
    response_model=Transcript,
    summary="Get a transcript",
    **route(
        scope=READ,
        errors={404: (), 422: TRANSCRIPT_422, **TRANSCRIPT_RENDER_ERRORS},
        extra_responses={200: TRANSCRIPT_200},
        query=True,
    ),
)
async def get_transcript(
    principal: Reader, store: Blobs, settings: ApiSettings, transcript_id: uuid.UUID, options: TranscriptOptions
) -> Response:
    """`format=json` (the default) is the canonical document; `vtt`, `srt` and `txt` are exports
    derived on request. Views and exports are rendered: a tenant has a few renders in progress at
    once (503 `busy` with `Retry-After` beyond them); a repeated request is served from a cache."""
    reading = transcripts.Reading(principal.tenant, store, settings)
    return send(await transcripts.by_id(reading, transcript_id, options))
