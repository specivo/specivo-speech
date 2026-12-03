"""Decode request audio in memory: ffprobe and ffmpeg read stdin and write stdout.

Nothing here touches the file system, so the realtime worker never stores audio.
"""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 16000

# Untrusted input: read only from the pipe (no files, no URLs, so playlist formats such
# as HLS or concat cannot reach anything) and only through plain audio demuxers.
_INPUT_GUARD = ["-protocol_whitelist", "pipe", "-format_whitelist", "wav,mp3,ogg,flac"]


class BadAudio(ValueError):
    """The bytes are not audio that ffmpeg can decode."""


@dataclass(frozen=True)
class DecodedAudio:
    pcm: np.ndarray  # float32 mono samples at 16 kHz
    sample_rate: int  # of the input
    channels: int  # of the input

    @property
    def duration_ms(self) -> int:
        return int(round(len(self.pcm) * 1000 / SAMPLE_RATE))

    @property
    def resampled(self) -> bool:
        return self.sample_rate != SAMPLE_RATE

    def rms_dbfs(self) -> float:
        if len(self.pcm) == 0:
            return -math.inf
        rms = float(np.sqrt(np.mean(np.square(self.pcm, dtype=np.float64))))
        return 20 * math.log10(rms) if rms > 0 else -math.inf


def probe(data: bytes, timeout: float) -> tuple[int, int]:
    """Return (sample_rate, channels) of the first audio stream."""
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            *_INPUT_GUARD,
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate,channels",
            "-of",
            "json",
            "-i",
            "pipe:0",
        ],
        data,
        timeout,
    )
    try:
        stream = json.loads(proc.stdout)["streams"][0]
        return int(stream["sample_rate"]), int(stream["channels"])
    except (ValueError, KeyError, IndexError) as exc:
        raise BadAudio("no audio stream found") from exc


def decode(data: bytes, timeout: float = 5.0, max_seconds: float = 31.0) -> DecodedAudio:
    """Decode WAV/MP3/Ogg/FLAC to 16 kHz mono float32, entirely in memory.

    Output stops after ``max_seconds``, so a small, highly compressed body cannot
    expand into an unbounded amount of samples. Callers pass their limit plus a margin
    and treat a result longer than the limit as too long.
    """
    if not data:
        raise BadAudio("empty body")
    sample_rate, channels = probe(data, timeout)
    proc = _run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            *_INPUT_GUARD,
            "-i",
            "pipe:0",
            "-vn",
            "-t",
            f"{max_seconds:g}",
            "-f",
            "f32le",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "pipe:1",
        ],
        data,
        timeout,
    )
    pcm = np.frombuffer(proc.stdout, dtype=np.float32).copy()
    return DecodedAudio(pcm=pcm, sample_rate=sample_rate, channels=channels)


def _run(cmd: list[str], data: bytes, timeout: float) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise BadAudio("audio could not be decoded in time") from exc
    if proc.returncode != 0:
        raise BadAudio("audio could not be decoded")
    return proc
