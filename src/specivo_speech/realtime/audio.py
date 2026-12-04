"""Decode request audio in memory: ffprobe and ffmpeg read stdin and write stdout.

Nothing here touches the file system, so the realtime worker never stores audio. The
tools run through the media runner (``media.runner``) with the pipe guard: the ``pipe``
protocol alone (no files, no URLs, so playlist formats such as HLS or concat cannot
reach anything), plain audio demuxers, audio decoders, and the runner's limits.
"""

from __future__ import annotations

import json
import math
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from specivo_speech.media.formats import PIPE_DECODE, PIPE_PROBE
from specivo_speech.media.runner import (
    PIPE_IN,
    PIPE_OUT,
    Arg,
    Tool,
    ToolCall,
    ToolFailed,
    ToolIO,
    ToolLimits,
    ToolStopped,
    run_media_tool,
)

SAMPLE_RATE = 16000
# Address space of one decode (Linux); the container's limit applies on top.
_MEMORY_BYTES = 1024 * 1024 * 1024
# ffprobe's JSON answer about one stream.
_PROBE_OUTPUT_BYTES = 64 * 1024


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
    template: list[Arg] = ["-select_streams", "a:0", "-show_entries", "stream=sample_rate,channels"]
    template += ["-of", "json", "-i", PIPE_IN]
    proc = _run(ToolCall(Tool.FFPROBE, template, PIPE_PROBE, _limits(timeout, _PROBE_OUTPUT_BYTES)), data)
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
    template: list[Arg] = [
        "-threads",
        "1",
        "-i",
        PIPE_IN,
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-t",
        f"{max_seconds:g}",
        "-f",
        "f32le",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        PIPE_OUT,
    ]
    # float32 samples of at most max_seconds, plus a margin.
    max_output = int(SAMPLE_RATE * 4 * (max_seconds + 1))
    proc = _run(ToolCall(Tool.FFMPEG, template, PIPE_DECODE, _limits(timeout, max_output)), data)
    pcm = np.frombuffer(proc.stdout, dtype=np.float32).copy()
    return DecodedAudio(pcm=pcm, sample_rate=sample_rate, channels=channels)


_workdir_path: Path | None = None
_workdir_lock = threading.Lock()


def _workdir() -> Path:
    """An empty private directory as the tools' working directory (nothing is written),
    made again when something (a temporary-file cleaner) removed it."""
    global _workdir_path
    with _workdir_lock:
        if _workdir_path is None or not _workdir_path.is_dir():
            _workdir_path = Path(tempfile.mkdtemp(prefix="speech-realtime-"))
        return _workdir_path


def _limits(timeout: float, max_output: int) -> ToolLimits:
    return ToolLimits(wall_secs=timeout, cpu_secs=int(timeout) + 1, memory_bytes=_MEMORY_BYTES, output_bytes=max_output)


def _run(call: ToolCall, data: bytes):
    try:
        return run_media_tool(call, ToolIO(workdir=_workdir(), stdin=data))
    except ToolFailed as exc:
        if exc.reason == "timeout":
            raise BadAudio("audio could not be decoded in time") from exc
        raise BadAudio("audio could not be decoded") from exc
    except ToolStopped as exc:  # pragma: no cover - nothing stops a realtime decode
        raise BadAudio("audio could not be decoded") from exc
