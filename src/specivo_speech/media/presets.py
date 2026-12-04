"""Output presets, and the conversion that writes one and checks it.

Only ``recognition`` exists yet: the audio every recogniser gets (FLAC, 16 kHz, mono,
16 bit). Lossless, about half the size of WAV, and no loudness processing (models are
trained on unprocessed speech).

Every conversion maps one audio stream (``-map 0:a:<n>``), drops video, subtitles,
data, metadata and chapters (video is never decoded), stops after the deployment's
longest duration (``-t``), and is probed again afterwards: one audio stream, the
preset's codec, rate and channels, and a duration within tolerance of the input's. A
conversion never hands back a file it did not check.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core.errors import MediaRefused
from specivo_speech.media.formats import FILE_DECODE
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import MediaInfo, probe
from specivo_speech.media.runner import INPUT, OUTPUT, Arg, Tool, ToolCall, ToolFailed, ToolIO, run_media_tool

log = logging.getLogger("media.presets")

# Leeway for container overhead on top of the preset's raw size.
_OUTPUT_SLACK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class AudioPreset:
    name: str
    container: str  # ffmpeg muxer
    codec: str  # encoder, and the codec name the output probe must show
    sample_rate: int
    channels: int
    sample_fmt: str
    # An upper bound of the encoded size per second (raw PCM for a lossless codec).
    max_bytes_per_sec: int

    def max_output_bytes(self, secs: float) -> int:
        return int(self.max_bytes_per_sec * secs * 1.1) + _OUTPUT_SLACK_BYTES


RECOGNITION = AudioPreset(
    name="recognition",
    container="flac",
    codec="flac",
    sample_rate=16000,
    channels=1,
    sample_fmt="s16",
    max_bytes_per_sec=16000 * 2,
)


def _tolerance_ms(expected_ms: int) -> int:
    """How far the output's duration may differ from the input's: 1 s or 2 %."""
    return max(1000, expected_ms // 50)


def _template(preset: AudioPreset, stream: int, max_secs: float, threads: int) -> list[Arg]:
    return [
        "-threads",
        str(threads),
        "-i",
        INPUT,
        "-map",
        f"0:a:{stream}",
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-t",
        f"{max_secs:.3f}",
        "-ac",
        str(preset.channels),
        "-ar",
        str(preset.sample_rate),
        "-sample_fmt",
        preset.sample_fmt,
        "-c:a",
        preset.codec,
        "-f",
        preset.container,
        OUTPUT,
    ]


@dataclass(frozen=True)
class Probed:
    """A file in a job's scratch directory, and what its probe found."""

    path: Path
    info: MediaInfo


def convert(
    preset: AudioPreset,
    source: Probed,
    policy: MediaPolicy,
    stream: int = 0,
    stop: Callable[[], bool] | None = None,
) -> Probed:
    """Write ``preset`` from one audio stream of ``source`` next to it (in the scratch
    directory) and check the result. Raises ``MediaRefused``, ``ToolStopped``, or
    ``ToolFailed`` (``signal``: killed from outside, worth another attempt); never
    leaves a partial output behind."""
    workdir = source.path.parent
    output = workdir / f"{preset.name}.{preset.container}"
    max_secs = policy.max_duration_secs
    secs = min(max_secs, (source.info.duration_ms or max_secs * 1000) / 1000)
    limits = policy.convert_limits(secs, preset.max_output_bytes(secs))
    try:
        run_media_tool(
            ToolCall(Tool.FFMPEG, _template(preset, stream, max_secs, policy.threads), FILE_DECODE, limits),
            ToolIO(workdir=workdir, input_path=source.path, output_path=output),
            stop,
        )
        info = probe(output, workdir, policy, stop)
        verify(preset, info, source.info, max_secs)
    except ToolFailed as exc:
        output.unlink(missing_ok=True)
        if exc.reason == "signal":
            raise
        log.debug("ffmpeg refused a file: %s", exc.result.stderr[-2000:])
        if exc.reason in ("timeout", "cpu", "output"):
            raise MediaRefused("media_limit_exceeded", f"conversion {exc.reason}") from exc
        raise MediaRefused("unsupported_input", "conversion refused the file") from exc
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return Probed(path=output, info=info)


def verify(preset: AudioPreset, out: MediaInfo, source: MediaInfo, max_secs: float) -> None:
    """The output is what the preset promises, and as long as the input (``MediaRefused``
    ``media_check_failed`` otherwise)."""
    streams = out.audio
    if out.stream_count != 1 or len(streams) != 1:
        raise MediaRefused("media_check_failed", "stream count")
    got = streams[0]
    if (got.codec, got.sample_rate, got.channels) != (preset.codec, preset.sample_rate, preset.channels):
        raise MediaRefused("media_check_failed", "format")
    if out.duration_ms is None or out.duration_ms <= 0:
        raise MediaRefused("media_check_failed", "no duration")
    if source.duration_ms is None:
        return
    expected = min(source.duration_ms, round(max_secs * 1000))
    if abs(out.duration_ms - expected) > _tolerance_ms(expected):
        raise MediaRefused("media_check_failed", f"duration {out.duration_ms} of {expected} ms")
