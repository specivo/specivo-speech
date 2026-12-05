"""Which preset encoders the installed ffmpeg has: checked once at a media worker's start.

A deployment's ffmpeg may be built without ``libopus`` (the ``playback`` preset) or
the native ``aac`` encoder (``playback-aac``). Without this check such a conversion
fails in ffmpeg and reads as ``unsupported_input``, which blames the file. The media
worker runs ``ffmpeg -encoders`` through the runner (the same launcher and sandbox as
every tool run, no input file), keeps the encoders of ``core.conversions.ENCODERS`` it
found, refuses a preset it lacks with ``preset_unavailable`` (``MediaPolicy.require_encoder``)
and records the list on its worker row, from which the API answers
``GET /v1/capabilities`` and refuses such a request at submit.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from specivo_speech.core.conversions import ENCODERS
from specivo_speech.media import formats, runner

_LIMITS = runner.ToolLimits(wall_secs=15, cpu_secs=10, memory_bytes=0, output_bytes=1024 * 1024)


def parse(listing: bytes) -> frozenset[str]:
    """The audio encoders of ``ffmpeg -encoders`` that a preset uses. Each line after
    the ``------`` rule is ``<flags> <name> <description>``; audio flags start with ``A``."""
    found: set[str] = set()
    started = False
    for raw in listing.decode("ascii", "replace").splitlines():
        line = raw.strip()
        if not started:
            started = line.startswith("---")
            continue
        parts = line.split(maxsplit=2)
        if len(parts) >= 2 and parts[0].startswith("A") and parts[1] in ENCODERS:
            found.add(parts[1])
    return frozenset(found)


def available() -> frozenset[str]:
    """The preset encoders the installed ffmpeg has. Raises what the runner raises
    (``ToolFailed``, ``SandboxFailed``, ``FileNotFoundError`` without ffmpeg)."""
    with tempfile.TemporaryDirectory(prefix="speech-encoders-") as workdir:
        call = runner.ToolCall(runner.Tool.FFMPEG, ["-encoders"], formats.FILE_PROBE, _LIMITS)
        result = runner.run_media_tool(call, runner.ToolIO(Path(workdir)))
    return parse(result.stdout)
