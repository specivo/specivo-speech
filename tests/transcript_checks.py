"""Every transcript document of the tests is checked against the published JSON Schema
(``schemas/speech-transcript-1.json``) and the model's own rules (``conftest`` checks each
document the worker stores)."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator

from specivo_speech.transcript.v1 import Transcript

SCHEMA = Path(__file__).resolve().parent.parent / "schemas" / "speech-transcript-1.json"


@functools.cache
def validator() -> Validator:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def assert_valid(document: dict[str, Any]) -> Transcript:
    """The document passes the schema and the model; returns the model."""
    errors = sorted(validator().iter_errors(document), key=lambda e: list(e.path))
    assert not errors, [f"{list(e.path)}: {e.message}" for e in errors[:5]]
    return Transcript.model_validate(document)
