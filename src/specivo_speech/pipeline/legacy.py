"""The assembled segments in the shape today's ``transcript.assemble`` reads.

``transcript.assemble`` was written for an engine's raw result (seconds, dicts). Until
it is rewritten on the stage types (the transcript package), this turns the assembled
segments back into that shape: times in seconds that round back to the same
milliseconds, ``words`` None or a list as the stages gave them, the speaker as
``assemble`` set it (``S1``, ``S2``, ...), and the language of the first recognised chunk
that has one (``auto`` when none has).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages.types import RecSegment


def engine_raw(state: PipelineState, segments: Sequence[RecSegment]) -> dict[str, Any]:
    language = next((c.language for c in state.recognized or () if c.language), None)
    return {
        "result": {"segments": [_segment(s) for s in segments]},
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
