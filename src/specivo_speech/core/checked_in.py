"""Documents generated from the code and checked in (the OpenAPI document, the
transcript JSON Schema): write them, or check that the checked-in copy is current."""

from __future__ import annotations

import sys
from pathlib import Path


def write_or_check(path: Path, text: str, *, check: bool, target: str) -> int:
    """Write ``text`` to ``path``; with ``check``, return 1 (and say which ``make`` target
    regenerates it) when the file differs instead."""
    if check:
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        if current != text:
            print(f"{path} is out of date: run `make {target}`", file=sys.stderr)
            return 1
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return 0
