"""The installed ffmpeg's version, through the runner like every other tool run (for
``specivo-speech doctor``)."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from specivo_speech.media import formats, runner

_VERSION = re.compile(rb"ffmpeg version n?(\d+)\.(\d+)")
_LIMITS = runner.ToolLimits(wall_secs=15, cpu_secs=10, memory_bytes=0, output_bytes=64 * 1024)


def ffmpeg_version() -> tuple[int, int] | None:
    """(major, minor) of ``ffmpeg -version``; None when it does not say (a git build)."""
    with tempfile.TemporaryDirectory(prefix="speech-doctor-") as workdir:
        call = runner.ToolCall(runner.Tool.FFMPEG, ["-version"], formats.FILE_PROBE, _LIMITS)
        result = runner.run_media_tool(call, runner.ToolIO(Path(workdir)))
    found = _VERSION.search(result.stdout)
    return (int(found.group(1)), int(found.group(2))) if found else None
