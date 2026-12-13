"""Output presets, and the conversion that writes one and checks it.

Only ``recognition`` exists yet: the audio every recogniser gets (FLAC, 16 kHz, mono,
16 bit). Lossless, about half the size of WAV, and no loudness processing (models are
trained on unprocessed speech).

Every conversion maps one audio stream (``-map 0:a:<n>``), drops video, subtitles,
data, metadata and chapters (only audio decoders are allowed, so no video frame is
decoded), fills the gaps of the input's timestamps with silence (``media.timeline``), so a
transcript's times are the recording's own, and is probed again afterwards: one audio
stream, the preset's codec, rate and channels, not longer than the deployment's longest
duration (else ``duration_too_long``: the input was longer than it said), and at least half
of a duration the input's header states. A duration that was unknown or only estimated is
not held against the output. A conversion never hands back a file it did not check.

Its time is budgeted from the input's duration (``MediaPolicy.budget_secs``), its length
and its output's size from the input's size alone (``MediaPolicy.size_secs``: a header
that understates the length cuts nothing), so a jump in the timestamps of a small file cannot
write hours of silence. An output that goes on to that bound was cut there. When the input really
holds that much audio (an MP3 of 8 kbit/s, a FLAC of silence), it is written again without
filling gaps, at most the deployment's longest duration, and accepted only when that is sure
to keep the recording's times: the container has no timestamps, or the length is the one the
header states exactly. Anything else is ``media_check_failed``.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused, more_than_its_size
from specivo_speech.media import packets
from specivo_speech.media.convert import exact_duration, tolerance_ms, written_secs
from specivo_speech.media.formats import FILE_DECODE
from specivo_speech.media.packets import Timeline
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import MediaInfo, probe
from specivo_speech.media.room import require_room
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
from specivo_speech.media.timeline import Reading, at_most, converted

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
# An output this close to the time budget's end was cut there.
_CUT_SLACK_MS = 100
# Containers without timestamps: they have no gaps to fill.
_NO_TIMESTAMPS = ("aac", "mp3", "amr", "flac")


@dataclass(frozen=True)
class _Pass:
    """One run of the conversion: how much it may write, and whether it fills gaps."""

    max_secs: float
    fill: bool


def _template(preset: AudioPreset, stream: int, how: _Pass, threads: int, reading: Reading) -> list[Arg]:
    longest_ms = round(how.max_secs * 1000)
    written = converted(preset.sample_rate, preset.channels, preset.sample_fmt)
    return [
        "-threads",
        str(threads),
        # More would take from the memory that the silence of a gap needs (``media.timeline``).
        "-filter_threads",
        "1",
        *reading.options(),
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
        "-af",
        f"{written},{reading.filters(longest_ms)}" if how.fill else at_most(longest_ms),
        "-ac",
        str(preset.channels),
        "-ar",
        str(preset.sample_rate),
        "-sample_fmt",
        preset.sample_fmt,
        "-c:a",
        preset.codec,
        *(reading.packet_filter() if how.fill else ()),
        "-f",
        preset.container,
        OUTPUT,
    ]


@dataclass(frozen=True)
class Probed:
    """A file in a job's scratch directory, and what its probe found."""

    path: Path
    info: MediaInfo
    # A source's packets, by which ``info`` is corrected (``media.packets``); None: not known.
    timeline: Timeline | None = None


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
    so nothing can change it between the check and its upload.

    Silence written into gaps may not make the copy longer than an exact header and the file's
    packets allow: then the copy without it is used when that has the stated length, or is
    itself longer (the header is wrong), else the file is refused."""
    size = source.path.stat().st_size
    longest = policy.max_duration_secs + 1
    timeline = source.timeline
    budget = policy.budget_secs(source.info, size, stream)
    job = _Job(preset, source, policy, stream, stop, budget, packets.reading(source.info, timeline))
    filled = _Pass(min(written_secs(policy.size_secs(source.info, size, stream)), longest), fill=True)
    made = _write(job, filled)
    cut = filled.max_secs < longest and _fills(made.info, filled)
    if not cut and not _grown(source.info, made.info, timeline):
        if packets.lost_start(made.info.duration_ms or 0, source.info, timeline, (0, None)):
            shutil.rmtree(made.path.parent, ignore_errors=True)
            raise MediaRefused("media_check_failed", "the start of late audio is not where it was")
        _tell_lost_gap(made.info, timeline)
        return made
    dense = _write(job, _Pass(longest, fill=False))
    if (_fills(dense.info, filled) or not cut) and _times_kept(source.info, dense.info):
        shutil.rmtree(made.path.parent, ignore_errors=True)
        return dense
    shutil.rmtree(dense.path.parent, ignore_errors=True)
    if not cut and _longer(dense.info, source.info):
        return made  # the header is wrong about the samples themselves: it says nothing of gaps
    shutil.rmtree(made.path.parent, ignore_errors=True)
    message = more_than_its_size(policy.lowest_kbps(source.info, stream)) if cut else None
    raise MediaRefused("media_check_failed", f"more than {made.info.duration_ms} ms with its gaps", message=message)


def _longer(out: MediaInfo, source: MediaInfo) -> bool:
    """``out`` is longer than the exact length the header states."""
    stated = source.duration_ms or 0
    return exact_duration(source) and (out.duration_ms or 0) > stated + tolerance_ms(stated)


def _grown(source: MediaInfo, out: MediaInfo, timeline: Timeline | None) -> bool:
    """The output is longer than the header states, and the packets do not explain it."""
    if not _longer(out, source):
        return False
    return timeline is None or (out.duration_ms or 0) > timeline.length_ms + tolerance_ms(timeline.length_ms)


def _tell_lost_gap(made: MediaInfo, timeline: Timeline | None) -> None:
    """A conversion is refused for it; the words of a transcript are all there without the gap,
    only their times after it are early."""
    if timeline is None:
        return
    missing = timeline.length_ms - (made.duration_ms or 0)
    if timeline.unclear:
        log.warning("The recognition audio lacks the gaps of a source whose clock goes to and fro")
    elif timeline.lost_a_gap(missing):
        log.warning("The recognition audio lacks a gap of %d ms where the source changes its format", missing)


def _fills(out: MediaInfo, how: _Pass) -> bool:
    """The output goes on to where the run was told to stop."""
    return (out.duration_ms or 0) >= how.max_secs * 1000 - _CUT_SLACK_MS


def _times_kept(source: MediaInfo, out: MediaInfo) -> bool:
    """An output written without filling gaps has the source's times: there are none, and the
    audio does not start late."""
    if source.offset_ms:
        return False
    made, stated = out.duration_ms or 0, source.duration_ms or 0
    if source.container in _NO_TIMESTAMPS:
        return source.duration_estimated or made * 2 >= stated
    return exact_duration(source) and abs(made - stated) <= tolerance_ms(stated)


@dataclass(frozen=True)
class _Job:
    preset: AudioPreset
    source: Probed
    policy: MediaPolicy
    stream: int
    stop: Callable[[], bool] | None
    budget_secs: float
    reading: Reading


def _write(job: _Job, how: _Pass) -> Probed:
    """One run, its output taken, probed and checked."""
    preset, source, policy, stop = job.preset, job.source, job.policy, job.stop
    workdir = source.path.parent
    output = workdir / f"{preset.name}.{preset.container}"
    max_bytes = preset.max_output_bytes(how.max_secs)
    require_room(workdir, preset.max_output_bytes(written_secs(job.budget_secs)), "the recognition audio")
    limits = policy.convert_limits(job.budget_secs, max_bytes)
    template = _template(preset, job.stream, how, policy.threads, job.reading)
    checked: Path | None = None
    try:
        run_media_tool(
            ToolCall(Tool.FFMPEG, template, FILE_DECODE, limits),
            ToolIO(workdir=workdir, input_path=source.path, output_path=output),
            stop,
        )
        checked = Path(tempfile.mkdtemp(prefix="checked-", dir=workdir))
        copy = take_output(output, checked, max_bytes)
        output.unlink()
        info = probe(copy, checked, policy, stop)
        # A cut output, and one without its gaps, are held against the header by the caller.
        whole = how.fill and not _fills(info, how)
        verify(preset, info, source.info if whole else source.info.with_duration(None), policy.max_duration_secs)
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
