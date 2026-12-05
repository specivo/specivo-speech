"""The JSON Schema of the time map, version 1, generated from ``core.timemap.TimeMap``.

``python -m specivo_speech.core.timemap_schema`` writes ``schemas/speech-time-map-1.json``;
``--check`` fails when the checked-in file differs (``make time-map-schema``, ``make
lint``). Every object is open (``additionalProperties``), so a reader of version 1 keeps
working when fields are added. The rules a JSON Schema cannot express are in its
description.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from specivo_speech.core import timemap
from specivo_speech.core.checked_in import write_or_check

DOCUMENT = Path(f"schemas/{timemap.FORMAT}-{timemap.VERSION}.json")
DIALECT = "https://json-schema.org/draft/2020-12/schema"

DESCRIPTION = """\
The time map of Specivo Speech, format version 1 (`"format": "speech-time-map"`, \
`"version": 1`): where each moment of a job's source file is in the job's output. \
Returned as `result.time_map` by every conversion and edit job. Times are integer \
milliseconds.

Rules beyond this schema: `spans` follow the source in order without gaps: the first \
starts at 0, each starts where the one before ended, and `src_end_ms > src_start_ms`. A \
source time `t` in a `keep`, `silence` or `beep` span maps to \
`out_start_ms + (t - src_start_ms)`; in a `cut` span to `out_start_ms` (every moment of \
a cut collapses to the cut point, and `out_start_ms` = `out_end_ms`). The output spans \
follow each other the same way. Map a range by mapping both ends; a range wholly inside \
cuts becomes empty. `identity` is true when no span is a `cut`.

Compatibility: inside version 1 fields are only added. Ignore fields you do not know; \
treat an unknown `spans[].kind` (listed in `x-known-values`) like `keep` when its output \
length equals its source length, else like `cut`. A change that removes or redefines a \
field makes version 2."""


def build() -> dict[str, Any]:
    schema = timemap.TimeMap.model_json_schema(mode="validation")
    # A document always names its format and version, though the model fills them in.
    schema["required"] = ["format", "version", *(f for f in schema["required"] if f not in ("format", "version"))]
    schema["description"] = DESCRIPTION
    return {"$schema": DIALECT, **schema}


def render(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write or check the time map JSON Schema.")
    parser.add_argument("--check", action="store_true", help="fail when the checked-in schema is out of date")
    parser.add_argument("--output", type=Path, default=DOCUMENT)
    args = parser.parse_args(argv)
    return write_or_check(args.output, render(build()), check=args.check, target="time-map-schema")


if __name__ == "__main__":
    sys.exit(main())
