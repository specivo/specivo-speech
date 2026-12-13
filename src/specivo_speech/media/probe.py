"""Probe: what a file holds (container, streams, duration), and whether it is accepted.

``probe`` runs ffprobe through the runner in two passes. The first reads the headers
only (``-nofind_stream_info``: no frame is decoded) for the streams' types and count.
When every stream is audio, a second, full probe runs with the audio decoder
whitelist. A file with any other stream (video) keeps the first pass: what its headers
claim, with an unknown duration or rate left unknown; the real duration comes from the
probe of the converted audio, which the service wrote itself.

``check`` refuses what the media worker never processes. Each refusal is a
``MediaRefused`` with a fixed code; the tool's own message goes to the debug log only
(it can quote the file's metadata).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from specivo_speech.core import conversions
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media.formats import FILE_PROBE, FILE_STREAMS, looks_like_playlist
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.runner import INPUT, LIMIT_REASONS, Arg, Tool, ToolCall, ToolFailed, ToolIO, run_media_tool

log = logging.getLogger("media.probe")

_HEAD_BYTES = 512
_STATE_THE_END = ("matroska,webm", "ogg")
_ESTIMATED_DURATION = conversions.ESTIMATED_DURATION_CONTAINERS


@dataclass(frozen=True)
class AudioStream:
    """One audio stream; ``index`` counts audio streams only (``-map 0:a:<index>``)."""

    index: int
    codec: str | None
    sample_rate: int | None
    channels: int | None
    duration_ms: int | None

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "codec": self.codec,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True)
class MediaInfo:
    """A probe's result, as stored in a file's ``media`` column."""

    container: str
    duration_ms: int | None
    stream_count: int
    audio: tuple[AudioStream, ...]
    has_video: bool
    # The duration is a guess (from a bit rate): no output is held against it. Not stored.
    duration_estimated: bool = False
    # The file's first timestamp, from which ffmpeg counts (often a few ms below 0). Not stored.
    start_ms: int = 0

    def with_duration(self, duration_ms: int | None) -> MediaInfo:
        return replace(self, duration_ms=duration_ms, duration_estimated=False)

    def to_json(self) -> dict[str, Any]:
        return {
            "container": self.container,
            "duration_ms": self.duration_ms,
            "stream_count": self.stream_count,
            "has_video": self.has_video,
            "audio_streams": [s.to_json() for s in self.audio],
        }


def _int(value: object) -> int | None:
    """A positive number, or None (missing, ``N/A``, or 0 for "not known")."""
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _ms(value: object) -> int | None:
    try:
        secs = float(str(value))
    except (TypeError, ValueError):
        return None
    return round(secs * 1000) if math.isfinite(secs) and secs >= 0 else None


def _start_ms(value: object) -> int:
    try:
        secs = float(str(value))
    except (TypeError, ValueError):
        return 0
    return round(secs * 1000) if math.isfinite(secs) else 0


def _length(duration: int | None, start: int, container: str, *, only_audio: bool) -> int | None:
    """These containers state where the recording ends, not how long it is: audio that starts
    at 5 s of 35 is 30 s long. A video keeps what its header says (its audio may start later)."""
    if duration is None or start <= 0 or not only_audio or container not in _STATE_THE_END:
        return duration
    return max(0, duration - start)


def parse(document: bytes) -> MediaInfo:
    """ffprobe's JSON (``-show_format -show_streams``) as a ``MediaInfo``."""
    try:
        data = json.loads(document)
        fmt = data["format"]
        streams = list(data.get("streams") or [])
    except (ValueError, KeyError, TypeError) as exc:
        raise MediaRefused("unsupported_input", "probe output unreadable") from exc
    audio = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
    found = tuple(
        AudioStream(
            index=i,
            codec=s.get("codec_name"),
            sample_rate=_int(s.get("sample_rate")),
            channels=_int(s.get("channels")),
            duration_ms=_ms(s.get("duration")),
        )
        for i, s in enumerate(audio)
    )
    duration = _ms(fmt.get("duration"))
    if duration is None:
        known = [s.duration_ms for s in found if s.duration_ms is not None]
        duration = max(known) if known else None
    container = str(fmt.get("format_name") or "unknown")
    start = _start_ms(fmt.get("start_time"))
    duration = _length(duration, start, container, only_audio=len(audio) == len(streams))
    return MediaInfo(
        container=container,
        duration_ms=duration,
        stream_count=len(streams),
        audio=found,
        has_video=any(isinstance(s, dict) and s.get("codec_type") == "video" for s in streams),
        duration_estimated=duration is not None and container in _ESTIMATED_DURATION,
        start_ms=start,
    )


def _only_audio(document: bytes) -> bool:
    try:
        streams = json.loads(document).get("streams") or []
    except (ValueError, AttributeError):
        return False
    return bool(streams) and all(isinstance(s, dict) and s.get("codec_type") == "audio" for s in streams)


def refuse_playlists(path: Path) -> None:
    """A text playlist or manifest is refused by its first bytes, before any tool runs."""
    with path.open("rb") as handle:
        head = handle.read(_HEAD_BYTES)
    if looks_like_playlist(head):
        raise MediaRefused("format_not_allowed", "playlist or manifest")


def _refusal(exc: ToolFailed) -> MediaRefused:
    if exc.reason in LIMIT_REASONS:
        return MediaRefused("media_limit_exceeded", f"probe {exc.reason}", limit=exc.reason)
    if exc.reason == "crash":
        return MediaRefused("unsupported_input", "probe crashed", crashed=True)
    if "not on whitelist" in exc.result.stderr:
        return MediaRefused("format_not_allowed", "container not on the whitelist")
    return MediaRefused("unsupported_input", "probe refused the file")


def _run(path: Path, workdir: Path, policy: MediaPolicy, stop: Callable[[], bool] | None, full: bool) -> bytes:
    """One ffprobe run: the headers only (no decoder list, no frame decoded), or the
    full probe of an audio-only file (audio decoders only)."""
    args: list[Arg] = [] if full else ["-nofind_stream_info"]
    args += ["-show_format", "-show_streams", "-of", "json", "-i", INPUT]
    guard = FILE_PROBE if full else FILE_STREAMS
    try:
        result = run_media_tool(
            ToolCall(Tool.FFPROBE, args, guard, policy.probe_limits()),
            ToolIO(workdir=workdir, input_path=path),
            stop,
        )
    except ToolFailed as exc:
        if exc.reason == "signal":
            raise
        log.debug("ffprobe refused a file: %s", safe_error(exc))
        raise _refusal(exc) from exc
    return result.stdout


def probe(path: Path, workdir: Path, policy: MediaPolicy, stop: Callable[[], bool] | None = None) -> MediaInfo:
    """Probe ``path`` (inside ``workdir``) as the module docstring says. Raises
    ``MediaRefused`` for a file ffprobe cannot read, or reads only past a limit;
    ``ToolStopped`` when stopped; ``ToolFailed`` (``signal``) when the tool was killed
    from outside, which another attempt may survive."""
    refuse_playlists(path)
    headers = _run(path, workdir, policy, stop, full=False)
    if not _only_audio(headers):
        return parse(headers)
    return parse(_run(path, workdir, policy, stop, full=True))


def check(info: MediaInfo, policy: MediaPolicy) -> None:
    """Refuse what the media worker never processes: no audio, too many streams, too long."""
    if not info.audio:
        raise MediaRefused("no_audio_stream")
    if info.stream_count > policy.max_streams:
        raise MediaRefused("too_many_streams", str(info.stream_count))
    if info.duration_ms is not None and info.duration_ms > policy.max_duration_secs * 1000:
        raise MediaRefused("duration_too_long", str(info.duration_ms))
