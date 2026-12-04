"""The transcript document, format version 1 (``"format": "speech-transcript", "version": 1``).

Times are integer milliseconds from the start of the media. Inside version 1 fields are
only added: readers ignore fields they do not know and treat unknown ``warnings[].code``,
``flags`` and ``stages[].stage`` values as "unknown, not fatal". Every model therefore
allows extra fields. The JSON Schema published for the format is generated from these
models.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

FORMAT = "speech-transcript"
VERSION = 1

_OPEN = ConfigDict(extra="allow")


class Timeline(BaseModel):
    model_config = _OPEN

    file_id: uuid.UUID = Field(description="The file whose playback matches the times.")
    edit_id: uuid.UUID | None = None
    derived_from: uuid.UUID | None = Field(default=None, description="The transcript this one was re-timed from.")


class Source(BaseModel):
    model_config = _OPEN

    file_id: uuid.UUID
    duration_ms: int | None = Field(ge=0)
    channels: int | None = Field(default=None, ge=1)
    timeline: Timeline


class LanguageShare(BaseModel):
    model_config = _OPEN

    code: str
    speech_ms: int = Field(ge=0)
    share: float = Field(ge=0, le=1)


class Stage(BaseModel):
    model_config = _OPEN

    stage: str = Field(
        description="`prepare`, `vad`, `language_id`, `recognition`, `alignment`, `diarization`, `punctuation`."
    )
    status: Literal["ok", "partial", "skipped", "failed"]
    reason: str | None = Field(default=None, description="For skipped, partial, failed.")
    model: str | None = None
    models: dict[str, str] | None = Field(default=None, description="Language to model id, when per language.")
    library: str | None = None
    location: Literal["local", "remote"] | None = None
    device: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)


class Range(BaseModel):
    model_config = _OPEN

    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)


class Speaker(BaseModel):
    model_config = _OPEN

    id: str = Field(description="`S1`, `S2`, ... in order of first speech; valid inside this transcript only.")
    label: str = Field(description="A generic `Speaker N`; the service knows no names.")
    speech_ms: int = Field(ge=0)
    segment_count: int = Field(ge=0)
    sample_ranges: list[Range] = Field(default_factory=list)


class Word(BaseModel):
    model_config = _OPEN

    w: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    conf: float | None = Field(ge=0, le=1)


class Segment(BaseModel):
    model_config = _OPEN

    id: int = Field(ge=0, description="Position from 0, in time order.")
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    speaker: str | None = Field(description="An id from `speakers`, or null without diarization.")
    language: str | None
    text: str
    text_raw: str | None
    confidence: float | None = Field(ge=0, le=1)
    words: list[Word] | None = Field(description="Null when unknown; never an empty list standing in for unknown.")
    word_timings: Literal["native", "aligned", "unavailable", "failed", "not_requested"]
    flags: list[str] = Field(default_factory=list)


class TranscriptWarning(BaseModel):
    model_config = _OPEN

    code: str
    stage: str | None = None
    message: str


class Stats(BaseModel):
    model_config = _OPEN

    segment_count: int = Field(ge=0)
    word_count: int = Field(ge=0)
    speech_ms: int = Field(ge=0)


class Transcript(BaseModel):
    """A transcript, format version 1. Immutable: a change makes a new transcript."""

    model_config = ConfigDict(extra="allow", title="SpeechTranscriptV1")

    format: Literal["speech-transcript"] = FORMAT
    version: Literal[1] = VERSION
    id: uuid.UUID
    job_id: uuid.UUID
    created_at: datetime
    complete: bool
    client_ref: str | None
    metadata: dict[str, Any] | None
    source: Source
    request: dict[str, Any] = Field(description="The effective options after defaults.")
    languages: list[LanguageShare]
    stages: list[Stage]
    speakers: list[Speaker]
    segments: list[Segment]
    warnings: list[TranscriptWarning]
    stats: Stats
