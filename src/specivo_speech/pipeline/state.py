"""What a job's pipeline knows so far: the audio, its chunks, and each stage's output."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from specivo_speech.stages.types import (
    AudioRef,
    Chunk,
    LanguageSpan,
    RecognizedChunk,
    RecSegment,
    Region,
    StageName,
    Turn,
)

if TYPE_CHECKING:
    from specivo_speech.pipeline.languages import Detection


@dataclass(frozen=True)
class PipelineState:
    """``segments`` is the current text: the recognition's segments in time order, then
    as the alignment and the punctuation left them. None: the stage has not given it.
    ``detection``: what the language identification decided (the chunks carry it)."""

    audio: AudioRef
    chunks: tuple[Chunk, ...]
    regions: tuple[Region, ...] | None = None
    languages: tuple[LanguageSpan, ...] | None = None
    recognized: tuple[RecognizedChunk, ...] | None = None
    segments: tuple[RecSegment, ...] | None = None
    turns: tuple[Turn, ...] | None = None
    detection: Detection | None = None

    def with_output(self, stage: StageName, output: Any) -> PipelineState:
        """The state after ``stage`` gave ``output`` (a tuple of its output type)."""
        match stage:
            case StageName.VAD:
                return replace(self, regions=tuple(output))
            case StageName.LANGUAGE_ID:
                return replace(self, languages=tuple(output))
            case StageName.RECOGNITION:
                recognized = tuple(sorted(output, key=lambda c: c.chunk_index))
                return replace(self, recognized=recognized, segments=in_time_order(recognized))
            case StageName.DIARIZATION:
                return replace(self, turns=tuple(output))
            case _:  # alignment, punctuation: the segments, changed
                return replace(self, segments=tuple(output))


def in_time_order(recognized: tuple[RecognizedChunk, ...]) -> tuple[RecSegment, ...]:
    """All segments by start time; ties keep chunk order, then the recogniser's order."""
    return tuple(sorted((s for c in recognized for s in c.segments), key=lambda s: s.start_ms))
