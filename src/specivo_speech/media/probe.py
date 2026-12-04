"""Probe: what a file holds (container, streams, duration), and whether it is accepted.

``probe`` runs ffprobe through the runner with the container whitelist; ``check``
refuses what the media worker never processes. Each refusal is a ``MediaRefused`` with
a fixed code; the tool's own message goes to the debug log only (it can quote the
file's metadata).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specivo_speech.core.errors import MediaRefused
from specivo_speech.media.formats import FILE_PROBE, looks_like_playlist
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.runner import INPUT, Tool, ToolCall, ToolFailed, ToolIO, run_media_tool

log = logging.getLogger("media.probe")

_HEAD_BYTES = 512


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

    def to_json(self) -> dict[str, Any]:
        return {
            "container": self.container,
            "duration_ms": self.duration_ms,
            "stream_count": self.stream_count,
            "has_video": self.has_video,
            "audio_streams": [s.to_json() for s in self.audio],
        }


def _int(value: object) -> int | None:
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _ms(value: object) -> int | None:
    try:
        secs = float(str(value))
    except (TypeError, ValueError):
        return None
    return round(secs * 1000) if math.isfinite(secs) and secs >= 0 else None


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
    return MediaInfo(
        container=str(fmt.get("format_name") or "unknown"),
        duration_ms=duration,
        stream_count=len(streams),
        audio=found,
        has_video=any(isinstance(s, dict) and s.get("codec_type") == "video" for s in streams),
    )


def refuse_playlists(path: Path) -> None:
    """A text playlist or manifest is refused by its first bytes, before any tool runs."""
    with path.open("rb") as handle:
        head = handle.read(_HEAD_BYTES)
    if looks_like_playlist(head):
        raise MediaRefused("format_not_allowed", "playlist or manifest")


def _refusal(exc: ToolFailed) -> MediaRefused:
    if exc.reason in ("timeout", "cpu", "output"):
        return MediaRefused("media_limit_exceeded", f"probe {exc.reason}")
    if "not on whitelist" in exc.result.stderr:
        return MediaRefused("format_not_allowed", "container not on the whitelist")
    return MediaRefused("unsupported_input", "probe refused the file")


def probe(path: Path, workdir: Path, policy: MediaPolicy, stop: Callable[[], bool] | None = None) -> MediaInfo:
    """Probe ``path`` (inside ``workdir``). Raises ``MediaRefused`` for a file ffprobe
    cannot read, or reads only past a limit; ``ToolStopped`` when stopped; ``ToolFailed``
    (``signal``) when the tool was killed from outside, which another attempt may survive."""
    refuse_playlists(path)
    args = ["-show_format", "-show_streams", "-of", "json", "-i", INPUT]
    try:
        result = run_media_tool(
            ToolCall(Tool.FFPROBE, args, FILE_PROBE, policy.probe_limits()),
            ToolIO(workdir=workdir, input_path=path),
            stop,
        )
    except ToolFailed as exc:
        if exc.reason == "signal":
            raise
        log.debug("ffprobe refused a file: %s", exc.result.stderr[-2000:])
        raise _refusal(exc) from exc
    return parse(result.stdout)


def check(info: MediaInfo, policy: MediaPolicy) -> None:
    """Refuse what the media worker never processes: no audio, too many streams, too long."""
    if not info.audio:
        raise MediaRefused("no_audio_stream")
    if info.stream_count > policy.max_streams:
        raise MediaRefused("too_many_streams", str(info.stream_count))
    if info.duration_ms is not None and info.duration_ms > policy.max_duration_secs * 1000:
        raise MediaRefused("duration_too_long", str(info.duration_ms))
