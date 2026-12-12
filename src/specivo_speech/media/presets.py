"""Output presets, and the conversion that writes one and checks it.

Only ``recognition`` exists yet: the audio every recogniser gets (FLAC, 16 kHz, mono,
16 bit). Lossless, about half the size of WAV, and no loudness processing (models are
trained on unprocessed speech).

Every conversion maps one audio stream (``-map 0:a:<n>``), drops video, subtitles,
data, metadata and chapters (only audio decoders are allowed, so no video frame is
decoded), stops one second after the deployment's longest duration (``-t``), and is
probed again afterwards: one audio stream, the preset's codec, rate and channels, not
longer than that duration (else ``duration_too_long``: the input was longer than it
said), and at least half of a duration the input's header states. A duration that
was unknown or only estimated is not held against the output. A conversion never
hands back a file it did not check.

Its time is budgeted from the input's duration (``MediaPolicy.budget_secs``); its
output is capped at the preset's size for the longest duration accepted.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media.formats import FILE_DECODE
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import MediaInfo, probe
from specivo_speech.media.runner import (
    INPUT,
    LIMIT_REASONS,
    OUTPUT,
    Arg,
    Tool,
    ToolCall,
    ToolFailed,
    ToolIO,
    run_media_tool,
    take_output,
)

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


# Over the longest duration by this much, the input was longer than it said.
_OVER_MAX_MS = 500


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
        f"{max_secs + 1:.3f}",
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
    leaves a partial output behind.

    The tool writes into a file the runner created for it (its only write right). Once
    it and everything it started are gone, the output is copied (``take_output``) into
    a new directory that no call was granted; that copy is probed, checked and returned,
    so nothing can change it between the check and its upload."""
    workdir = source.path.parent
    output = workdir / f"{preset.name}.{preset.container}"
    max_secs = policy.max_duration_secs
    secs = policy.budget_secs(source.info, source.path.stat().st_size)
    max_bytes = preset.max_output_bytes(max_secs + 1)
    limits = policy.convert_limits(secs, max_bytes)
    checked: Path | None = None
    try:
        run_media_tool(
            ToolCall(Tool.FFMPEG, _template(preset, stream, max_secs, policy.threads), FILE_DECODE, limits),
            ToolIO(workdir=workdir, input_path=source.path, output_path=output),
            stop,
        )
        checked = Path(tempfile.mkdtemp(prefix="checked-", dir=workdir))
        copy = take_output(output, checked, max_bytes)
        output.unlink()
        info = probe(copy, checked, policy, stop)
        verify(preset, info, source.info, max_secs)
    except ToolFailed as exc:
        _discard(output, checked)
        if exc.reason == "signal":
            raise
        log.debug("ffmpeg refused a file: %s", safe_error(exc))
        if exc.reason in LIMIT_REASONS:
            raise MediaRefused("media_limit_exceeded", f"conversion {exc.reason}", limit=exc.reason) from exc
        crashed = exc.reason == "crash"
        raise MediaRefused("unsupported_input", f"conversion {exc.reason}", crashed=crashed) from exc
    except BaseException:
        _discard(output, checked)
        raise
    return Probed(path=copy, info=info)


def _discard(output: Path, checked: Path | None) -> None:
    output.unlink(missing_ok=True)
    if checked is not None:
        shutil.rmtree(checked, ignore_errors=True)


def verify(preset: AudioPreset, out: MediaInfo, source: MediaInfo, max_secs: float) -> None:
    """The output is what the preset promises, not longer than ``max_secs`` (else
    ``duration_too_long``), and at least half as long as a duration the input's
    header states (``media_check_failed`` otherwise)."""
    streams = out.audio
    if out.stream_count != 1 or len(streams) != 1:
        raise MediaRefused("media_check_failed", "stream count")
    got = streams[0]
    if (got.codec, got.sample_rate, got.channels) != (preset.codec, preset.sample_rate, preset.channels):
        raise MediaRefused("media_check_failed", "format")
    if out.duration_ms is None or out.duration_ms <= 0:
        raise MediaRefused("media_check_failed", "no duration")
    if out.duration_ms > max_secs * 1000 + _OVER_MAX_MS:
        raise MediaRefused("duration_too_long", f"output {out.duration_ms} ms")
    if source.duration_ms is None or source.duration_estimated:
        return
    claimed = min(source.duration_ms, round(max_secs * 1000))
    if out.duration_ms * 2 < claimed:
        raise MediaRefused("media_check_failed", f"duration {out.duration_ms} of {claimed} ms")
