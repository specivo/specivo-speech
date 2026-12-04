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
        description="`json` is the canonical document (format version 1). `vtt` (WebVTT), `srt` (SubRip) and "
        "`txt` (plain text) are exports derived on request; they carry no language, confidence, words, stages "
        "or warnings.",
    )
    words: bool = Field(
        default=True,
        description="JSON: false sets every segment's `words` to null and leaves its `word_timings` as recorded "
        "(`native` or `aligned` says the words exist; ask with `words=true` to get them).",
    )
    from_ms: int | None = Field(
        default=None,
        ge=0,
        description="Only segments that intersect [from_ms, to_ms), in JSON and in the exports. A ranged JSON "
        "view is not a standalone document: segment `id`s stay those of the whole transcript, and `stats`, "
        "`speakers` and `languages` still describe the whole transcript.",
    )
    to_ms: int | None = Field(default=None, ge=1)
    speakers: bool | None = Field(
        default=None,
        description="Exports: speaker labels (`Speaker 1`); default: shown when the transcript has speakers. "
        "`vtt`: a voice span `<v Speaker 1>` on every cue; `srt`: a `Speaker 1: ` prefix on every cue; `txt`: "
        "one paragraph per speaker turn, `Speaker 1: text`.",
    )
    timestamps: bool = Field(
        default=True,
        description="`txt`: `[hh:mm:ss]` before each paragraph (on a line of its own when it has no speaker).",
    )
    max_cue_ms: int = Field(
        default=7000,
        ge=1000,
        le=60000,
        description="`vtt`, `srt`: a segment longer than this is split into several cues (between words when "
        "it has word timings, else in proportion to its text).",
    )
    max_line_chars: int = Field(
        default=84,
        ge=20,
        le=200,
        description="`vtt`, `srt`: the most characters of a cue; a cue over half of it is shown on two lines.",
    )
