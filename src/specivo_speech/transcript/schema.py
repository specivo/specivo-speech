"""The JSON Schema of the transcript format, version 1, generated from ``transcript.v1``.

``python -m specivo_speech.transcript.schema`` writes ``schemas/speech-transcript-1.json``;
``--check`` fails when the checked-in file differs (``make transcript-schema``, ``make
lint``). The schema describes the document a reader accepts (validation mode): every
model is open (``additionalProperties``), so a reader of version 1 keeps working when
fields are added. The rules a JSON Schema cannot express (segment order and ids, words
inside their segment, speaker references) are listed in its description and checked
by the model's validator.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from specivo_speech.core.checked_in import write_or_check
from specivo_speech.transcript import v1

DOCUMENT = Path(f"schemas/{v1.FORMAT}-{v1.VERSION}.json")
DIALECT = "https://json-schema.org/draft/2020-12/schema"

DESCRIPTION = """\
A transcript of Specivo Speech, format version 1 (`"format": "speech-transcript"`, \
`"version": 1`). Times are integer milliseconds from the start of the media named by \
`source.timeline.file_id`.

Compatibility: inside version 1 fields are only added. Ignore fields you do not know; \
treat unknown values of `warnings[].code`, `segments[].flags`, `stages[].stage` and \
`stages[].reason` (listed in `x-known-values`) as unknown, not fatal. A change that \
removes or redefines a field makes version 2.

Rules beyond this schema: `segments[].id` is the position from 0; segments are sorted by \
`start_ms`; `end_ms > start_ms`; `speaker` is null or an id of `speakers`; `words` is \
null or a non-empty list, sorted, each word inside its segment; `stats.segment_count` is \
the number of segments."""


def build() -> dict[str, Any]:
    schema = v1.Transcript.model_json_schema(mode="validation")
    # A document always names its format and version, though the model fills them in.
    schema["required"] = ["format", "version", *(f for f in schema["required"] if f not in ("format", "version"))]
    schema["description"] = DESCRIPTION
    return {"$schema": DIALECT, **schema}


def render(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write or check the transcript JSON Schema.")
    parser.add_argument("--check", action="store_true", help="fail when the checked-in schema is out of date")
    parser.add_argument("--output", type=Path, default=DOCUMENT)
    args = parser.parse_args(argv)
    return write_or_check(args.output, render(build()), check=args.check, target="transcript-schema")


if __name__ == "__main__":
    sys.exit(main())
