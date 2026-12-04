"""``GET /v1/transcripts/{id}`` and ``GET /v1/jobs/{id}/transcript``: how to render it."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from specivo_speech.api.v1.schemas.common import RequestModel


class TranscriptFormat(StrEnum):
    JSON = "json"
    VTT = "vtt"
    SRT = "srt"
    TXT = "txt"


class TranscriptQuery(RequestModel):
    """How to render a transcript. Exports are derived on request and never stored.
    Unknown query parameters are refused."""

    format: TranscriptFormat = Field(
        default=TranscriptFormat.JSON,
        description="`json` is the canonical document. This release serves `json` only; the exports answer "
        "422 `format_unavailable`.",
    )
    words: bool = Field(
        default=True,
        description="JSON: false sets every segment's `words` to null and leaves its `word_timings` as recorded "
        "(`native` or `aligned` says the words exist; ask with `words=true` to get them).",
    )
    from_ms: int | None = Field(
        default=None,
        ge=0,
        description="Only segments that intersect [from_ms, to_ms). `stats`, `speakers` and `languages` "
        "still describe the whole transcript.",
    )
    to_ms: int | None = Field(default=None, ge=1)
    speakers: bool | None = Field(default=None, description="Exports: speaker labels; default true when diarized.")
    timestamps: bool = Field(default=True, description="`txt`: `[00:00:15]` before each turn.")
    max_cue_ms: int = Field(default=7000, ge=1000, le=60000, description="`vtt`, `srt`: longest cue.")
    max_line_chars: int = Field(default=84, ge=20, le=200, description="`vtt`, `srt`: characters per cue (two lines).")
