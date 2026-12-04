"""Stage outputs as checkpoint bytes, and back: one codec for every stage.

A checkpoint is ``{"schema": SCHEMA, "stage": <name>, "output": [...]}`` in JSON. ``load``
returns None for anything it cannot read as this stage's output of this schema (another
schema, another stage, damaged bytes): the stage then runs again, which is always safe.
Raise ``SCHEMA`` whenever a stage type changes shape.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import TypeAdapter, ValidationError

from specivo_speech.stages.types import LanguageSpan, RecognizedChunk, RecSegment, Region, StageName, Turn

SCHEMA = 1

# What each stage outputs; tuples throughout (the types are frozen).
_OUTPUTS: dict[StageName, TypeAdapter[Any]] = {
    StageName.VAD: TypeAdapter(tuple[Region, ...]),
    StageName.LANGUAGE_ID: TypeAdapter(tuple[LanguageSpan, ...]),
    StageName.RECOGNITION: TypeAdapter(tuple[RecognizedChunk, ...]),
    StageName.ALIGNMENT: TypeAdapter(tuple[RecSegment, ...]),
    StageName.DIARIZATION: TypeAdapter(tuple[Turn, ...]),
    StageName.PUNCTUATION: TypeAdapter(tuple[RecSegment, ...]),
}


def dump(stage: StageName, output: Any) -> bytes:
    body = _OUTPUTS[stage].dump_python(tuple(output), mode="json")
    return json.dumps(
        {"schema": SCHEMA, "stage": str(stage), "output": body}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def load(stage: StageName, data: bytes) -> Any | None:
    try:
        document = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(document, dict) or document.get("schema") != SCHEMA or document.get("stage") != str(stage):
        return None
    try:
        return _OUTPUTS[stage].validate_python(document.get("output"))
    except ValidationError:
        return None
