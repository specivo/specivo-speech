"""Media helpers the batch daemon needs in every profile (no WhisperX imports)."""

from __future__ import annotations

import subprocess
from pathlib import Path


def duration_seconds(filepath: Path) -> float:
    """Media duration in seconds via ffprobe; 0.0 when it cannot be read.

    The same as ``engines.whisperx_script.get_duration_seconds``, kept here because the
    CPU image must not need WhisperX for a GigaAM file.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(filepath),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        val = result.stdout.strip()
        if val and val != "N/A":
            return float(val)
    except (subprocess.TimeoutExpired, ValueError, FileNotFoundError):
        pass
    return 0.0
