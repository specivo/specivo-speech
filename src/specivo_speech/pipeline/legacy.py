"""The pipeline's outcome in the shape today's ``transcript.assemble`` reads.

``assemble`` was written for an engine's raw result (seconds, dicts). Until it is
rewritten on the stage types, this turns the segments back into that shape: times in
seconds that round back to the same milliseconds, ``words`` None or a list as the stage
gave them, the speaker label as the recogniser set it, and the language of the first
chunk that has one (``auto`` when none has).
"""

from __future__ import annotations

from typing import Any

from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages.types import RecSegment


def engine_raw(state: PipelineState) -> dict[str, Any]:
    language = next((c.language for c in state.recognized or () if c.language), None)
    return {
        "result": {"segments": [_segment(s) for s in state.segments or ()]},
        "detected_language": language or "auto",
    }


def _segment(segment: RecSegment) -> dict[str, Any]:
    words = None
    if segment.words is not None:
        words = [{"w": w.w, "start": w.start_ms / 1000, "end": w.end_ms / 1000, "conf": w.conf} for w in segment.words]
    return {
        "start": segment.start_ms / 1000,
        "end": segment.end_ms / 1000,
        "text": segment.text,
        "text_raw": segment.text_raw,
        "speaker": segment.speaker,
        "words": words,
    }
