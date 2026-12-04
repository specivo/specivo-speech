"""``GET /v1/transcripts/{id}``: a transcript as format version 1 JSON or an export."""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from specivo_speech.api.v1.routers._contract import READ, not_built, route
from specivo_speech.transcript.v1 import Transcript

router = APIRouter(prefix="/transcripts", tags=["transcripts"])


class TranscriptFormat(StrEnum):
    JSON = "json"
    VTT = "vtt"
    SRT = "srt"
    TXT = "txt"


class TranscriptQuery(BaseModel):
    """How to render a transcript. Exports are derived on request and never stored."""

    model_config = ConfigDict(extra="forbid")

    format: TranscriptFormat = Field(default=TranscriptFormat.JSON, description="`json` is the canonical document.")
    words: bool = Field(default=True, description="JSON: false drops every `words` list.")
    from_ms: int | None = Field(default=None, ge=0, description="Only segments that intersect [from_ms, to_ms).")
    to_ms: int | None = Field(default=None, ge=1)
    speakers: bool | None = Field(default=None, description="Exports: speaker labels; default true when diarized.")
    timestamps: bool = Field(default=True, description="`txt`: `[00:00:15]` before each turn.")
    max_cue_ms: int = Field(default=7000, ge=1000, le=60000, description="`vtt`, `srt`: longest cue.")
    max_line_chars: int = Field(default=84, ge=20, le=200, description="`vtt`, `srt`: characters per cue (two lines).")


TranscriptOptions = Annotated[TranscriptQuery, Query()]

TRANSCRIPT_200 = {
    "description": "The transcript. `json`: the canonical document (format version 1). The exports: "
    "`text/vtt`, `application/x-subrip`, `text/plain`, UTF-8.",
    "content": {
        "text/vtt": {"schema": {"type": "string"}},
        "application/x-subrip": {"schema": {"type": "string"}},
        "text/plain": {"schema": {"type": "string"}},
    },
}


@router.get(
    "/{transcript_id}",
    response_model=Transcript,
    summary="Get a transcript",
    **route(
        scope=READ,
        errors={404: (), 422: ("invalid_params", "format_unavailable")},
        extra_responses={200: TRANSCRIPT_200},
    ),
)
async def get_transcript(transcript_id: uuid.UUID, options: TranscriptOptions) -> Response:
    raise not_built()
