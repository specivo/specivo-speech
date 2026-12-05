"""``GET /v1/transcripts/{id}``: a transcript as format version 1 JSON, or exported as WebVTT,
SubRip or plain text. ``DELETE /v1/transcripts/{id}`` (added in 0.2.0) deletes it."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from specivo_speech.api.blobs import Blobs, blob_io, chunks
from specivo_speech.api.v1.routers._contract import BATCH, READ, route
from specivo_speech.api.v1.routers.deletion_receipts import RECEIPT_HEADER
from specivo_speech.api.v1.schemas.transcripts import TranscriptQuery
from specivo_speech.api.v1.security import Reader, Writer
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
# A transcript deleted by retention or by DELETE (added in 0.2.0).
TRANSCRIPT_410 = ("transcript_expired", "transcript_deleted")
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
        errors={404: (), 410: TRANSCRIPT_410, 422: TRANSCRIPT_422, **TRANSCRIPT_RENDER_ERRORS},
        extra_responses={200: TRANSCRIPT_200},
        query=True,
    ),
)
async def get_transcript(
    principal: Reader, store: Blobs, settings: ApiSettings, transcript_id: uuid.UUID, options: TranscriptOptions
) -> Response:
    """`format=json` (the default) is the canonical document; `vtt`, `srt` and `txt` are exports
    derived on request. Views and exports are rendered: a tenant has a few renders in progress at
    once (503 `busy` with `Retry-After` beyond them); a repeated request is served from a cache.
    410 `transcript_expired` once retention deleted it, `transcript_deleted` once it was deleted
    (added in 0.2.0)."""
    reading = transcripts.Reading(principal.tenant, store, settings)
    return send(await transcripts.by_id(reading, transcript_id, options))


@router.delete(
    "/{transcript_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a transcript",
    **route(
        scope=BATCH,
        errors={404: (), 422: ()},
        extra_responses={204: {"description": "Deleted.", "headers": RECEIPT_HEADER}},
    ),
)
async def delete_transcript(principal: Writer, store: Blobs, transcript_id: uuid.UUID) -> Response:
    """Delete the transcript's content now, before its retention would. Its job stays (its
    `result.transcript_id` too); reading the transcript then answers 410 `transcript_deleted`. The
    answer comes after the content is removed; `Deletion-Receipt` names the receipt. Deleting a deleted
    transcript answers 204 again, without a receipt. Added in 0.2.0."""
    receipt_id = await transcripts.delete(principal.tenant, transcript_id, store, principal.key_id)
    headers = {"Deletion-Receipt": str(receipt_id)} if receipt_id else None
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
