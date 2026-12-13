"""The transcript document, format version 1 (``"format": "speech-transcript", "version": 1``).

Times are integer milliseconds from the start of the media named by
``source.timeline.file_id``. Inside version 1 fields are only added: readers ignore
fields they do not know and treat unknown ``warnings[].code``, ``flags``,
``stages[].stage`` and ``stages[].reason`` values as "unknown, not fatal" (they carry
``x-known-values``). ``word_timings`` and a stage's ``status`` are closed for version 1.
Every model therefore allows extra fields.

The JSON Schema published for the format (``schemas/speech-transcript-1.json``) is
generated from these models (``transcript.schema``). The rules a JSON Schema cannot
state (segment ids are positions, segments sorted by start, ``end_ms > start_ms``, words
sorted inside their segment, unique speaker ids that segments refer to,
``stats.segment_count``) are checked by ``Transcript``'s validator, so every document the service writes passes
them, and the tests validate each document against both.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

FORMAT = "speech-transcript"
VERSION = 1

# The values the service writes today; readers treat any other value as unknown.
STAGES = ("prepare", "vad", "language_id", "recognition", "alignment", "diarization", "punctuation")
STAGE_REASONS = ("not_requested", "not_needed", "native", "no_model", "failed", "no_turn", "not_finished")
# Flags of a re-timed transcript's segments, and its warning (added in 0.4.0).
EDITED = "edited"
EDITED_RANGE_OVERLAP = "edited_range_overlap"
TEXT_NOT_TRIMMED = "text_not_trimmed"
SEGMENT_FLAGS = ("forced_cut", "overlap", "low_confidence", EDITED, EDITED_RANGE_OVERLAP)
WARNING_CODES = (
    "word_timings_unavailable",
    "diarization_unavailable",
    "alignment_unavailable",
    "alignment_failed",
    "diarization_failed",
    "punctuation_failed",
    "language_id_failed",
    "language_uncertain",
    "mixed_language_suspected",
    "languages_merged",
    TEXT_NOT_TRIMMED,
)

WordTimings = Literal["native", "aligned", "unavailable", "failed", "not_requested"]
StageStatus = Literal["ok", "partial", "skipped", "failed"]

_OPEN = ConfigDict(extra="allow")


def _known(values: tuple[str, ...], text: str) -> Any:
    """A string that only grows: its current values in ``x-known-values``."""
    return Field(description=text, json_schema_extra={"x-known-values": list(values)})


class Timeline(BaseModel):
    """On which file's timeline the times are."""

    model_config = _OPEN

    file_id: uuid.UUID = Field(description="The file whose playback matches the times.")
    edit_id: uuid.UUID | None = Field(default=None, description="The edit that made that file, after a re-time.")
    derived_from: uuid.UUID | None = Field(default=None, description="The transcript this one was re-timed from.")


class Source(BaseModel):
    model_config = _OPEN

    file_id: uuid.UUID = Field(description="The file the job transcribed.")
    duration_ms: int | None = Field(ge=0, description="The media's duration, when known.")
    channels: int | None = Field(default=None, ge=1, description="Audio channels of the source, when known.")
    timeline: Timeline


class LanguageShare(BaseModel):
    model_config = _OPEN

    code: str = Field(description="Language code, as on the segments.")
    speech_ms: int = Field(ge=0, description="Speech time of the segments in this language.")
    share: float = Field(ge=0, le=1, description="`speech_ms` over the speech time of all segments with a language.")


class DetectedLanguage(BaseModel):
    model_config = _OPEN

    code: str = Field(description="Language code.")
    share: float = Field(
        ge=0,
        le=1,
        description="Whole file: its share of the summed confidence of the samples. Per chunk (`code_switching: "
        "segments`): its share of the identified speech after smoothing.",
    )


class Stage(BaseModel):
    """What one stage of the pipeline did. Engine-neutral: model ids are catalogue ids."""

    model_config = _OPEN

    stage: str = _known(STAGES, "The stage.")
    status: StageStatus = Field(description="`partial`: it ran, but not for every segment (see `reason`).")
    reason: str | None = Field(
        default=None,
        description="For `skipped`, `partial`, `failed`: `not_requested`, `not_needed` (nothing to do, e.g. "
        "the language was given), `native` (the recogniser did it), `no_model`, `failed`, `no_turn` "
        "(diarization: some segments overlap no speaker turn), or an error code.",
        json_schema_extra={"x-known-values": list(STAGE_REASONS)},
    )
    model: str | None = Field(default=None, description="The catalogue id of the model that ran.")
    models: dict[str, str] | None = Field(default=None, description="Language to model id, when per language.")
    library: str | None = Field(default=None, description="The adapter's library and its version.")
    location: Literal["local", "remote"] | None = Field(
        default=None, description="`remote`: audio left the deployment (see `vendor`, `region`)."
    )
    vendor: str | None = None
    region: str | None = None
    device: str | None = Field(default=None, description="`cuda`, `cpu`, `mps`; absent for remote.")
    fallback_from: str | None = Field(default=None, description="The model that failed before this one.")
    confidence_kind: str | None = Field(
        default=None, description="What segment `confidence` means for this recogniser (recognition only)."
    )
    word_unit: str | None = Field(default=None, description="Alignment: what a word is (`word`, `character`).")
    skipped_languages: list[str] | None = Field(default=None, description="Languages the stage did not cover.")
    candidates: list[str] | None = Field(default=None, description="Language identification: the allowed answers.")
    detected: list[DetectedLanguage] | None = Field(
        default=None,
        description="Language identification: the languages it found, largest share first. Added in 0.2.0.",
    )
    duration_ms: int | None = Field(default=None, ge=0, description="How long the stage ran.")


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
    sample_ranges: list[Range] = Field(
        default_factory=list,
        description="Up to three stretches (at most 10 s each) where only this speaker talks, longest first.",
    )
    channel: int | None = Field(default=None, ge=0, description="With channel diarization: the source channel.")


class Word(BaseModel):
    model_config = _OPEN

    w: str = Field(description="The word as it appears in the segment's `text`, with attached punctuation.")
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    conf: float | None = Field(ge=0, le=1)


class Segment(BaseModel):
    model_config = _OPEN

    id: int = Field(ge=0, description="Position from 0, in time order.")
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=1, description="Above `start_ms`.")
    speaker: str | None = Field(description="An id from `speakers`, or null without diarization.")
    language: str | None = Field(description="The language the segment was routed to and recognised as.")
    text: str = Field(description="Display text, NFC, single spaces.")
    text_raw: str | None = Field(description="The recogniser's plain form, or null (always in a re-timed transcript).")
    confidence: float | None = Field(ge=0, le=1, description="Comparable only within one recogniser.")
    words: list[Word] | None = Field(description="Null when unknown; never an empty list standing in for unknown.")
    word_timings: WordTimings = Field(
        description="`native` (from the recogniser), `aligned` (from an aligner), `unavailable` (no model), "
        "`failed` (the aligner gave none for this segment), `not_requested`."
    )
    flags: list[str] = Field(
        default_factory=list,
        description="`forced_cut` (cut without a pause), `overlap` (another speaker talks at the same time), "
        "`low_confidence`. Added in 0.4.0, in a re-timed transcript: `edited` (an edited range touches the segment; "
        "the words in it are gone), `edited_range_overlap` (an edited range touches the segment, or may, and "
        "its words have no usable times: its text is kept whole and may hold what the range removed).",
        json_schema_extra={"items": {"type": "string", "x-known-values": list(SEGMENT_FLAGS)}},
    )


class TranscriptWarning(BaseModel):
    model_config = _OPEN

    code: str = _known(WARNING_CODES, "Stable code; switch on it, never on `message`.")
    stage: str | None = None
    message: str
    language: str | None = None
    languages: list[str] | None = Field(
        default=None,
        description="The languages it concerns (`mixed_language_suspected`, `languages_merged`). Added in 0.2.0.",
    )
    segments: int | None = Field(default=None, ge=0, description="How many segments it concerns.")
    segment_ids: list[int] | None = Field(
        default=None, description="The segments it concerns, by id (`text_not_trimmed`). Added in 0.4.0."
    )
    ranges: list[Range] | None = None


class Stats(BaseModel):
    model_config = _OPEN

    segment_count: int = Field(ge=0)
    word_count: int = Field(ge=0, description="Whitespace-separated tokens of the segments' text.")
    speech_ms: int = Field(ge=0, description="The sum of the segments' durations.")


class Transcript(BaseModel):
    """A transcript, format version 1. Immutable: a change makes a new transcript."""

    model_config = ConfigDict(extra="allow", title="SpeechTranscriptV1")

    format: Literal["speech-transcript"] = FORMAT
    version: Literal[1] = VERSION
    id: uuid.UUID
    job_id: uuid.UUID
    created_at: datetime
    complete: bool = Field(description="False for a partial transcript of a running or failed job.")
    client_ref: str | None = Field(description="As submitted; the service never reads it.")
    metadata: dict[str, Any] | None = Field(description="As submitted; the service never reads it.")
    source: Source
    request: dict[str, Any] = Field(description="The effective options after defaults.")
    languages: list[LanguageShare] = Field(description="By speech time, largest first.")
    stages: list[Stage]
    speakers: list[Speaker]
    segments: list[Segment]
    warnings: list[TranscriptWarning]
    stats: Stats

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        """The rules a JSON Schema cannot state."""
        speaker_ids = {s.id for s in self.speakers}
        if len(speaker_ids) != len(self.speakers):
            raise ValueError("speaker ids are not unique")
        previous_start = 0
        for position, segment in enumerate(self.segments):
            _check_segment(segment, position, previous_start, speaker_ids)
            previous_start = segment.start_ms
        if self.stats.segment_count != len(self.segments):
            raise ValueError("stats.segment_count is not the number of segments")
        return self


def _check_segment(segment: Segment, position: int, previous_start: int, speaker_ids: set[str]) -> None:
    where = f"segment {position}"
    if segment.id != position:
        raise ValueError(f"{where}: id is not its position")
    if segment.start_ms < previous_start:
        raise ValueError(f"{where}: segments are not sorted by start_ms")
    if segment.end_ms <= segment.start_ms:
        raise ValueError(f"{where}: end_ms is not above start_ms")
    if segment.speaker is not None and segment.speaker not in speaker_ids:
        raise ValueError(f"{where}: speaker {segment.speaker!r} is not in speakers")
    if segment.words is None:
        return
    if not segment.words:
        raise ValueError(f"{where}: words is an empty list (use null)")
    floor = segment.start_ms
    for word in segment.words:
        if word.start_ms < floor or word.end_ms < word.start_ms or word.end_ms > segment.end_ms:
            raise ValueError(f"{where}: words are not sorted inside the segment")
        floor = word.start_ms
