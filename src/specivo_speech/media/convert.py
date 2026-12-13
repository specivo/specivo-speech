"""Conversions: one audio stream of a file to a preset's format, checked before it counts.

The presets and options are ``core.conversions``. ``convert`` probes the input
(``media.probe``: headers first, a full probe for audio-only files), refuses what the
media worker never processes, resolves the output format against the chosen stream
(``targets``), runs ffmpeg once per output (one, or one per channel with ``split``) and
checks every output before it is handed back:

- **Format.** A probe of the output: one stream, audio, the preset's codec, sample
  rate and channel count.
- **Decoded duration.** The output is decoded once (``media.verify``) and its samples
  counted (not its timestamps); a file that does not decode fails. Every output is
  written with a gap in the input's timestamps filled with silence (``media.timeline``). Its
  container's duration and the decoded one must agree within the tolerance: a
  truncated file whose header still claims the whole length fails here.
- **Expected duration.** For an audio-only input whose duration is exact, the
  output's decoded duration must match it (or the clip's length) within the
  tolerance. For a video file, or a duration that is only estimated, the output
  must hold at least half of what the header claims (the rule of the recognition
  copy), and a clip no more than its length. Never longer than the deployment's maximum
  (``duration_too_long``). An output that fills the time budget was cut there and fails:
  the source holds more audio than its size and header let expect (``MediaPolicy.budget_secs``).
  An exact length that cannot fit in the budget is refused before anything is encoded.

The tolerance is 200 ms plus 0.5 % of the duration: encoders add or drop a few
frames at the edges (Opus pre-skip, AAC priming, the loudness filter's look-ahead).

Every command maps one audio stream, drops video, subtitles, data, metadata and
chapters, and is built from fixed strings and validated integers only: the channel
of ``split`` enters the ``pan`` filter as an integer, the clip as ``-ss`` and ``atrim``
with three decimals. The tool writes into a file the runner created; the output is
taken (``take_output``) into a directory no call was granted, and that copy is
probed, decoded, checked and returned. A failure removes every output of the call.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from specivo_speech.core.conversions import (
    MAX_SPLIT_CHANNELS,
    Channels,
    Container,
    KnownMedia,
    Loudness,
    Options,
    Preset,
    source_problems,
)
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused, more_than_its_size
from specivo_speech.core.output_sizes import ARCHIVE_DEFAULT_RATE, ARCHIVE_MAX_RATE, BITRATE_KBPS, RECOGNITION_RATE
from specivo_speech.media import packets
from specivo_speech.media import probe as media_probe
from specivo_speech.media.formats import FILE_DECODE, InputGuard, output_guard
from specivo_speech.media.packets import Timeline
from specivo_speech.media.policy import NO_HOOKS, VOICE_CODECS, Hooks, MediaPolicy
from specivo_speech.media.probe import AudioStream, MediaInfo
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
    ToolLimits,
    run_media_tool,
    take_output,
)
from specivo_speech.media.timeline import END_TO_END, GAP_FILL, SLACK, Reading, at_most
from specivo_speech.media.verify import decoded_ms

log = logging.getLogger("media.convert")

# Single-pass EBU R128 loudness normalisation for speech (``loudness: speech``).
LOUDNORM = "loudnorm=I=-16:TP=-1.5:LRA=11"
# Leeway for container overhead on top of the encoded size.
_OUTPUT_SLACK_BYTES = 1024 * 1024
_TOLERANCE_MS = 200
_TOLERANCE_SHARE = 0.005
# Over the longest duration by this much, the input was longer than it said.
_OVER_MAX_MS = 500
# An output this close to the time budget's end was cut there (an encoder's frame or two).
_CUT_SLACK_MS = 100
# An Ogg file gives the time of each page, not of each packet. When packets were left out of
# the last page (silence), the audio ends up to a page before the length the file states.
_OGG_PAGE_MS = 1500


@dataclass(frozen=True)
class OutputFormat:
    """What one output is: written with ``encoder`` and ``muxer``, checked against
    ``codec``, ``sample_rate`` and ``channels``."""

    codec: str  # the codec name a probe of the output must show
    encoder: str
    muxer: str
    extension: str
    sample_rate: int
    channels: int
    sample_fmt: str | None = None
    bitrate_kbps: int | None = None
    muxer_options: tuple[str, ...] = ()
    rereads_output: bool = False
    # Fixed encoder options (an edit's Opus runs in VoIP mode: see ``media.edit``).
    encoder_options: tuple[str, ...] = ()

    @property
    def max_bytes_per_sec(self) -> int:
        """An upper bound of the encoded size per second: twice the bit rate (variable
        bit rate overshoots), or 32-bit PCM for a lossless codec."""
        if self.bitrate_kbps is not None:
            return self.bitrate_kbps * 125 * 2
        return self.sample_rate * self.channels * 4

    def max_output_bytes(self, secs: float) -> int:
        return int(self.max_bytes_per_sec * secs * 1.1) + _OUTPUT_SLACK_BYTES

    @property
    def guard(self) -> InputGuard:
        """What a check of the output may read: its own demuxer and decoder only."""
        return output_guard(self.muxer, self.codec)

    def describe(self) -> dict[str, object]:
        """The format as the job's result shows it."""
        described: dict[str, object] = {
            "container": self.extension,
            "codec": self.codec,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
        }
        if self.bitrate_kbps is not None:
            described["bitrate_kbps"] = self.bitrate_kbps
        return described


@dataclass(frozen=True)
class Target:
    """One output to write: its format, and the source channel it takes (``split``)."""

    format: OutputFormat
    channel: int | None = None


def _playback(container: Container | None, channels: int) -> OutputFormat:
    muxer = str(container or Container.WEBM)
    return OutputFormat(
        codec="opus",
        encoder="libopus",
        muxer=muxer,
        extension=muxer,
        sample_rate=48_000,
        channels=channels,
        bitrate_kbps=BITRATE_KBPS[Preset.PLAYBACK] * channels,
    )


def _playback_aac(channels: int) -> OutputFormat:
    return OutputFormat(
        codec="aac",
        encoder="aac",
        muxer="mp4",
        extension="m4a",
        sample_rate=44_100,
        channels=channels,
        bitrate_kbps=BITRATE_KBPS[Preset.PLAYBACK_AAC] * channels,
        muxer_options=("-movflags", "+faststart"),
        rereads_output=True,
    )


def _flac(sample_rate: int, channels: int, sample_fmt: str | None) -> OutputFormat:
    return OutputFormat(
        codec="flac",
        encoder="flac",
        muxer="flac",
        extension="flac",
        sample_rate=sample_rate,
        channels=channels,
        sample_fmt=sample_fmt,
    )


def _kept_channels(preset: Preset, source: int | None) -> int:
    """``keep``: the source's channels, at most 2 for the playback presets (more are
    mixed down to stereo) and 8 for the archive; 2 when the source states none."""
    cap = MAX_SPLIT_CHANNELS if preset == Preset.ARCHIVE else 2
    return min(source or 2, cap)


def output_format(options: Options, stream: AudioStream, channels: int) -> OutputFormat:
    """The format of each output of ``options`` for this source stream."""
    if options.preset == Preset.PLAYBACK:
        return _playback(options.container, channels)
    if options.preset == Preset.PLAYBACK_AAC:
        return _playback_aac(channels)
    if options.preset == Preset.RECOGNITION:
        return _flac(RECOGNITION_RATE, 1, "s16")
    rate = min(stream.sample_rate, ARCHIVE_MAX_RATE) if stream.sample_rate else ARCHIVE_DEFAULT_RATE
    return _flac(rate, channels, None)


def targets(options: Options, stream: AudioStream) -> list[Target]:
    """The outputs to write: one, or with ``split`` one mono output per channel of the
    stream (``unsupported_input`` when the stream does not state its channels,
    ``too_many_channels`` above ``MAX_SPLIT_CHANNELS``)."""
    if options.channels == Channels.SPLIT:
        if stream.channels is None:
            raise MediaRefused("unsupported_input", "the stream does not state its channels")
        if stream.channels > MAX_SPLIT_CHANNELS:
            raise MediaRefused("too_many_channels", str(stream.channels))
        mono = output_format(options, stream, 1)
        return [Target(mono, channel) for channel in range(stream.channels)]
    count = 1 if options.channels == Channels.MONO else _kept_channels(options.preset, stream.channels)
    return [Target(output_format(options, stream, count))]


# -- the command -------------------------------------------------------------------


def _filters(options: Options, target: Target, longest_ms: int, reading: Reading) -> list[str]:
    """The filter chain; every sample is always written at its own time. The loudness filter
    makes timestamps of its own, so that comes before it, and what it leaves uneven or adds at
    the end after it."""
    chain: list[str] = []
    if target.channel is not None:
        chain.append(f"pan=mono|c0=c{int(target.channel)}")
    if options.loudness == Loudness.SPEECH:
        chain += [reading.filters(longest_ms), LOUDNORM, GAP_FILL]
        if options.end_ms is not None:
            chain.append(at_most(reading.length_ms(longest_ms)))
    else:
        chain.append(reading.filters(longest_ms))
    return ["-af", ",".join(chain)]


def stream_args(stream: int) -> list[Arg]:
    """Read one audio stream of the input and nothing else (no video, subtitles, data,
    metadata or chapters). Shared by conversions and edits."""
    return [
        "-i", INPUT, "-map", f"0:a:{int(stream)}", "-vn", "-sn", "-dn",
        "-map_metadata", "-1", "-map_chapters", "-1",
    ]  # fmt: skip


def encoder_args(fmt: OutputFormat) -> list[Arg]:
    """Encode to ``fmt`` and write it into the output slot. Shared by conversions and edits."""
    args: list[Arg] = ["-ac", str(int(fmt.channels)), "-ar", str(int(fmt.sample_rate))]
    if fmt.sample_fmt is not None:
        args += ["-sample_fmt", fmt.sample_fmt]
    args += ["-c:a", fmt.encoder]
    if fmt.bitrate_kbps is not None:
        args += ["-b:a", f"{int(fmt.bitrate_kbps)}k"]
    return [*args, *fmt.encoder_options, *fmt.muxer_options, "-f", fmt.muxer, OUTPUT]


# No encoder or library version in an output: it would tell a client which build decodes.
BITEXACT: tuple[Arg, ...] = ("-fflags", "+bitexact", "-flags:a", "+bitexact")


def template(options: Options, target: Target, max_secs: float, threads: int, reading: Reading) -> list[Arg]:
    """The ffmpeg arguments of one output (the runner adds the input guard and flags).
    ``max_secs``: the most media it writes (the job's time budget with its tolerance);
    ``reading``: how the source is read, with the clip the options name."""
    args: list[Arg] = ["-threads", str(int(threads)), "-filter_threads", "1", *reading.options()]
    args += [*stream_args(options.stream), *BITEXACT, "-threads", str(int(threads))]
    longest_ms = round((max_secs + 1) * 1000)
    return [*args, *_filters(options, target, longest_ms, reading), "-bsf:a", END_TO_END, *encoder_args(target.format)]


# -- what the output must hold --------------------------------------------------------


def tolerance_ms(duration_ms: int) -> int:
    return _TOLERANCE_MS + int(duration_ms * _TOLERANCE_SHARE)


@dataclass(frozen=True)
class Expectation:
    """What the output's decoded duration is checked against."""

    max_ms: int  # the deployment's maximum (``duration_too_long`` above it)
    exact_ms: int | None = None  # an audio-only input with an exact duration
    claimed_ms: int | None = None  # a header's claim: at least half of it
    clip_ms: int | None = None  # a clip: at most its length
    cut_ms: int | None = None  # where the tool was told to stop: the source holds more
    # The bit rate that stop follows from (``MediaPolicy.lowest_kbps``); None: from the length
    # the header states.
    lowest_kbps: float | None = None
    page_ms: int = 0  # how much earlier than stated the audio may end (``_OGG_PAGE_MS``)

    @classmethod
    def of(
        cls, source: MediaInfo, max_secs: float, start_ms: int | None = None, end_ms: int | None = None
    ) -> Expectation:
        """Of the whole ``source``, or of the clip from ``start_ms`` to ``end_ms``."""
        max_ms = round(max_secs * 1000)
        start = start_ms or 0
        whole = cls(max_ms=max_ms, clip_ms=end_ms - start if end_ms is not None else None)
        if source.duration_ms is None or source.duration_estimated:
            return whole
        length = max(0, min(source.duration_ms, end_ms or source.duration_ms, max_ms) - start)
        return replace(whole, claimed_ms=length) if source.has_video else replace(whole, exact_ms=length)

    def within(self, source: MediaInfo, stream: int, policy: MediaPolicy, size: int) -> Expectation:
        """The same of a run that stops at the end of the time budget of a source of ``size``
        bytes."""
        budget = policy.budget_secs(source, size, stream)
        by_size = budget == policy.size_secs(source, size, stream)
        sparse = source.container == "ogg" and source.audio[stream].codec in VOICE_CODECS
        return replace(
            self,
            cut_ms=round(written_secs(budget) * 1000),
            lowest_kbps=policy.lowest_kbps(source, stream) if by_size else None,
            page_ms=_OGG_PAGE_MS if sparse else 0,
        )


def check_format(fmt: OutputFormat, out: MediaInfo) -> None:
    if out.stream_count != 1 or len(out.audio) != 1:
        raise MediaRefused("media_check_failed", "stream count")
    got = out.audio[0]
    if (got.codec, got.sample_rate, got.channels) != (fmt.codec, fmt.sample_rate, fmt.channels):
        raise MediaRefused("media_check_failed", "format")


def _too_much(expect: Expectation, detail: str) -> MediaRefused:
    message = more_than_its_size(expect.lowest_kbps) if expect.lowest_kbps is not None else None
    return MediaRefused("media_check_failed", detail, message=message)


def check_fits(expect: Expectation) -> None:
    """Refuse, before anything is encoded, a source whose exact length cannot fit in the time
    budget: its output would be cut and fail (``cut_short``)."""
    if expect.exact_ms is None or expect.cut_ms is None:
        return
    if expect.exact_ms > expect.cut_ms + tolerance_ms(expect.exact_ms):
        raise _too_much(expect, f"claims {expect.exact_ms} ms, its size allows {expect.cut_ms} ms")


def check_whole(decoded: int, expect: Expectation) -> None:
    """``decoded`` milliseconds are all of the source's audio (or of the clip): not cut at the
    time budget, and as much as its header says."""
    if decoded > expect.max_ms + _OVER_MAX_MS:
        raise MediaRefused("duration_too_long", f"decoded {decoded} ms")
    if cut_short(decoded, expect):
        raise _too_much(expect, f"decoded {decoded} ms: cut at the time budget")
    if expect.exact_ms is not None:
        tolerance = tolerance_ms(expect.exact_ms)
        if not -tolerance - expect.page_ms <= decoded - expect.exact_ms <= tolerance:
            raise MediaRefused("media_check_failed", f"decoded {decoded} of {expect.exact_ms} ms")
    if expect.claimed_ms is not None and decoded * 2 < expect.claimed_ms:
        raise MediaRefused("media_check_failed", f"decoded {decoded} of a claimed {expect.claimed_ms} ms")
    if expect.clip_ms is not None and decoded > expect.clip_ms + tolerance_ms(expect.clip_ms):
        raise MediaRefused("media_check_failed", f"decoded {decoded} ms of a {expect.clip_ms} ms clip")


def check_gaps(decoded: int, timeline: Timeline | None, start_ms: int = 0, end_ms: int | None = None) -> None:
    """ffmpeg starts its filters again where the sample rate of the source changes, and a gap
    just there is not seen: the output lacks it, and all after it is too early."""
    if timeline is None:
        return
    expected = min(timeline.length_ms, end_ms or timeline.length_ms) - start_ms
    if timeline.lost_a_gap(expected - decoded):
        raise MediaRefused("media_check_failed", f"decoded {decoded} of {expected} ms: a gap is missing")


def check_part(decoded: int, run: _Run, expect: Expectation) -> None:
    """A clip is as long as the packets say, where ffmpeg may cut it wrong without a sign: in a
    container whose audio changes its format."""
    timeline, start, end = run.timeline, run.options.start_ms or 0, run.options.end_ms
    if timeline is None or not run.options.clipped or not timeline.changes:
        return
    expected = timeline.part_ms(start, end)
    if decoded < expected - tolerance_ms(expected) - expect.page_ms:
        raise MediaRefused("media_check_failed", f"decoded {decoded} of {expected} ms of the clip")


def check_clear(info: MediaInfo, timeline: Timeline | None, start_ms: int | None = None) -> None:
    """Refuses what would come out wrong without a sign: a clock that went to and fro and left a
    gap, and a clip that starts in a gap of a video whose audio starts later than the picture."""
    if timeline is None:
        return
    if timeline.unclear:
        raise MediaRefused("media_check_failed", "the clock goes to and fro, and there is a gap")
    if info.has_video and timeline.start > SLACK and start_ms and timeline.gap_at(start_ms):
        raise MediaRefused("media_check_failed", "the clip starts in a gap of audio that starts late")


def check_start(start_ms: int | None, reading: Reading, timeline: Timeline | None, expect: Expectation) -> None:
    """The clip starts before the recording's end (``clip_out_of_range``), and a source that has
    to be read from its beginning is not read further than its size allows."""
    if not start_ms:
        return
    if timeline is not None and start_ms >= round(timeline.start * 1000) + timeline.length_ms:
        raise MediaRefused("clip_out_of_range", f"start {start_ms} ms: the audio ends before it")
    if not reading.seek_ms and expect.cut_ms is not None and start_ms > expect.cut_ms:
        raise _too_much(expect, f"a clip from {start_ms} ms, its size allows {expect.cut_ms} ms")


def _check_duration(out: MediaInfo, decoded: int, expect: Expectation) -> None:
    if out.duration_ms is None or out.duration_ms <= 0 or decoded <= 0:
        raise MediaRefused("media_check_failed", "no audio decoded")
    check_whole(decoded, expect)
    if abs(out.duration_ms - decoded) > tolerance_ms(decoded):
        raise MediaRefused("media_check_failed", f"declared {out.duration_ms} ms, decoded {decoded} ms")


def cut_short(decoded: int, expect: Expectation) -> bool:
    """The audio goes on to where the tool was told to stop (the time budget), and not
    because a clip ends there: the output lacks the rest of the source."""
    if expect.cut_ms is None or (expect.clip_ms is not None and expect.clip_ms <= expect.cut_ms):
        return False
    return decoded >= expect.cut_ms - _CUT_SLACK_MS


def check_output(fmt: OutputFormat, out: MediaInfo, decoded: int, expect: Expectation) -> None:
    """The output is what the format promises and holds the audio it should, else a
    ``MediaRefused`` (``media_check_failed``, ``duration_too_long``)."""
    check_format(fmt, out)
    _check_duration(out, decoded, expect)


# -- running it ------------------------------------------------------------------------


@dataclass(frozen=True)
class Output:
    """A checked output in the scratch directory."""

    path: Path
    info: MediaInfo  # its probe, with the decoded duration
    format: OutputFormat
    channel: int | None


@dataclass(frozen=True)
class Converted:
    source: MediaInfo  # the probe of the input (its duration fixed when it was unknown)
    outputs: list[Output]
    tool_secs: float
    # False when the source's duration is only a header value or a guess and the run was a
    # clip, so nothing measured it: ``source.duration_ms`` is then not to be stored or mapped.
    source_duration_known: bool = True


def exact_duration(info: MediaInfo) -> bool:
    """The probe's duration is exact: audio only, stated, not estimated."""
    return info.duration_ms is not None and not info.duration_estimated and not info.has_video


def known_media(info: MediaInfo) -> KnownMedia:
    """What the probe tells the request's checks (the API checks the same against the
    file's stored probe: ``core.conversions.source_problems``)."""
    exact = info.duration_ms if exact_duration(info) else None
    return KnownMedia(audio_streams=len(info.audio), exact_duration_ms=exact, duration_ms=info.duration_ms)


def choose_stream(info: MediaInfo, index: int, start_ms: int | None = None) -> AudioStream:
    """The audio stream ``index`` (counting audio streams from 0): ``stream_not_found``,
    or ``clip_out_of_range`` for a clip from ``start_ms`` past the recording's exact end."""
    for problem in source_problems(known_media(info), index, start_ms):
        raise MediaRefused(problem.code, problem.message)
    return info.audio[index]


def written_secs(budget_secs: float) -> float:
    """The most media one output may hold: the job's time budget, its tolerance and a
    second. A header that understates the length cannot make an output grow past it."""
    return budget_secs + tolerance_ms(round(budget_secs * 1000)) / 1000 + 1


def _check_room(workdir: Path, outputs: list[Target], secs: float, max_output_bytes: int) -> None:
    """Room for every output and its checked copy (the tool's own file is removed
    after the copy), at most the job's output allowance (``media.room``)."""
    planned = min(sum(t.format.max_output_bytes(written_secs(secs)) for t in outputs), max_output_bytes)
    require_room(workdir, planned * 2, "the conversion")


@dataclass
class _Allowance:
    """What the job's outputs may still use together: bytes written and wall time.
    Each output's own limits are capped by it, so ``split`` cannot multiply them."""

    bytes_left: int
    wall_left: float

    def limits(self, own: ToolLimits) -> ToolLimits:
        if self.bytes_left <= 0 or self.wall_left <= 0:
            raise MediaRefused("media_limit_exceeded", "the job's output allowance is used up")
        wall = min(own.wall_secs, self.wall_left)
        return replace(
            own,
            wall_secs=wall,
            cpu_secs=min(own.cpu_secs, int(wall * own.cpu_secs / own.wall_secs) + 1),
            output_bytes=min(own.output_bytes, self.bytes_left),
        )

    def spend(self, size: int, seconds: float) -> None:
        self.bytes_left -= size
        self.wall_left -= seconds


@dataclass(frozen=True)
class _Run:
    source: Path
    info: MediaInfo
    options: Options
    policy: MediaPolicy
    stop: Callable[[], bool] | None
    secs: float  # the time budget of the source (``MediaPolicy.budget_secs``)
    allowance: _Allowance
    timeline: Timeline | None = None
    reading: Reading = Reading()


def _past_end(run: _Run, exc: MediaRefused) -> MediaRefused:
    """An empty output of a clip whose source's length was not known up front: the clip
    started after the end (``clip_out_of_range``), not a bad output."""
    if run.options.start_ms is not None and not exact_duration(run.info) and exc.code == "media_check_failed":
        return MediaRefused("clip_out_of_range", f"start {run.options.start_ms} ms: no audio after it")
    return exc


def refusal(exc: ToolFailed) -> MediaRefused:
    log.debug("ffmpeg refused a file: %s", safe_error(exc))
    if exc.reason in LIMIT_REASONS:
        return MediaRefused("media_limit_exceeded", f"conversion {exc.reason}", limit=exc.reason)
    return MediaRefused("unsupported_input", f"conversion {exc.reason}", crashed=exc.reason == "crash")


def _one(run: _Run, target: Target, index: int, expect: Expectation) -> tuple[Output, float]:
    """Write, take, probe, decode and check one output; returns it and the tool time."""
    workdir = run.source.parent
    fmt = target.format
    written = workdir / f"output-{index}.{fmt.extension}"
    secs = run.secs
    longest = written_secs(secs)
    limits = run.allowance.limits(run.policy.convert_limits(secs, fmt.max_output_bytes(longest)))
    max_bytes = limits.output_bytes
    call = ToolCall(
        Tool.FFMPEG,
        template(run.options, target, longest - 1, run.policy.threads, run.reading),
        FILE_DECODE,
        limits,
        rereads_output=fmt.rereads_output,
    )
    try:
        result = run_media_tool(call, ToolIO(workdir=workdir, input_path=run.source, output_path=written), run.stop)
    except ToolFailed as exc:
        if exc.reason == "signal":
            raise
        raise refusal(exc) from exc
    checked = Path(tempfile.mkdtemp(prefix="checked-", dir=workdir))
    copy = take_output(written, checked, max_bytes)
    written.unlink()
    run.allowance.spend(copy.stat().st_size, result.seconds)
    try:
        info = probe_output(copy, run.policy, run.stop)
    except MediaRefused as exc:
        raise _past_end(run, exc) from exc
    decoded = decoded_ms(copy, run.policy, secs, run.stop, fmt.guard)
    if decoded <= 0:
        raise _past_end(run, MediaRefused("media_check_failed", "no audio decoded"))
    check_output(fmt, info, decoded, expect)
    check_gaps(decoded, run.timeline, run.options.start_ms or 0, run.options.end_ms)
    check_part(decoded, run, expect)
    return Output(copy, info.with_duration(decoded), fmt, target.channel), result.seconds


def _cut_from_whole(run: _Run, target: Target, index: int, expect: Expectation) -> tuple[Output, float]:
    """One clip in two steps, where the filters may start again within the source: what they keep
    count of is then lost, and a start and an end would be applied once more to each part. All of
    the source is written first, as FLAC in the output's channels, and the clip is cut from that."""
    policy, options = run.policy, replace(run.options, start_ms=None, end_ms=None, loudness=Loudness.NONE)
    flac = Target(_flac(target.format.sample_rate, target.format.channels, None), target.channel)
    _check_room(run.source.parent, [flac], run.secs, policy.max_output_bytes)
    allowance = _Allowance(policy.max_output_bytes, policy.convert_limits(run.secs, 0).wall_secs)
    reading = packets.reading(run.info, run.timeline)
    everything = Expectation.of(run.info, policy.max_duration_secs)
    everything = everything.within(run.info, options.stream, policy, run.source.stat().st_size)
    whole, first = _one(replace(run, options=options, allowance=allowance, reading=reading), flac, index, everything)
    written = whole.path.rename(run.source.parent / f"output-whole-{index}.flac")
    late = run.reading.late_ms  # the whole output starts with the audio
    start, end = max(0, (run.options.start_ms or 0) - late), run.options.end_ms
    if end is not None and end <= late:
        raise MediaRefused("clip_out_of_range", f"end {end} ms: the audio starts after it")
    clip = replace(
        run,
        source=written,
        options=replace(run.options, stream=0),
        timeline=None,
        reading=packets.reading(whole.info, None, start, end - late if end is not None else None),
    )
    output, second = _one(clip, replace(target, channel=None), index, expect)
    written.unlink()
    check_part(output.info.duration_ms or 0, run, expect)
    return output, first + second


def probe_output(path: Path, policy: MediaPolicy, stop: Callable[[], bool] | None) -> MediaInfo:
    """The probe of an output the service wrote: one it cannot read failed its check."""
    try:
        return media_probe.probe(path, path.parent, policy, stop)
    except MediaRefused as exc:
        if exc.code in ("unsupported_input", "format_not_allowed"):
            raise MediaRefused("media_check_failed", f"output probe: {exc.detail}", crashed=exc.crashed) from exc
        raise


def _remove(workdir: Path) -> None:
    """Everything a conversion wrote in ``workdir`` (outputs and checked copies)."""
    for entry in workdir.iterdir():
        if entry.name.startswith("checked-") and entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        elif entry.name.startswith("output-"):
            entry.unlink(missing_ok=True)


def convert(source: Path, workdir: Path, options: Options, policy: MediaPolicy, hooks: Hooks = NO_HOOKS) -> Converted:
    """Convert ``source`` (a file directly in ``workdir``) as ``options`` say and check
    every output. Raises ``MediaRefused``, ``ScratchFull``, ``ToolStopped`` or
    ``ToolFailed`` (``signal``: killed from outside); leaves only the input behind when
    it raises."""
    if source.parent.resolve() != workdir.resolve():
        raise ValueError("the source must be in the working directory")
    if source.stat().st_size > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    stop = hooks.stop
    info = media_probe.probe(source, workdir, policy, stop)
    media_probe.check(info, policy)
    stream = choose_stream(info, options.stream)
    timeline = packets.read(source, info, options.stream, policy, stop)
    check_clear(info, timeline, options.start_ms)
    info = packets.corrected(info, timeline)
    choose_stream(info, options.stream, options.start_ms)
    planned = targets(options, stream)
    for target in planned:
        policy.require_writer(target.format.encoder, target.format.muxer)
    secs = policy.budget_secs(info, source.stat().st_size, options.stream)
    expect = Expectation.of(info, policy.max_duration_secs, options.start_ms, options.end_ms)
    expect = expect.within(info, options.stream, policy, source.stat().st_size)
    check_fits(expect)
    reading = packets.reading(info, timeline, options.start_ms, options.end_ms)
    check_start(options.start_ms, reading, timeline, expect)
    hooks.probed(info)
    _check_room(workdir, planned, secs, policy.max_output_bytes)
    # Every output together: the bytes the deployment allows, and twice one output's time.
    allowance = _Allowance(policy.max_output_bytes, 2 * policy.convert_limits(secs, 0).wall_secs)
    run = _Run(source, info, options, policy, stop, secs, allowance, timeline, reading)
    outputs: list[Output] = []
    # The filters start again only where the format changes, and lose what they counted: that
    # matters when the file's times are not the output's.
    in_two = options.clipped and timeline is not None and timeline.changes and not timeline.plain
    write = _cut_from_whole if in_two else _one
    tool_secs = 0.0
    try:
        for index, target in enumerate(planned):
            output, seconds = write(run, target, index, expect)
            outputs.append(output)
            tool_secs += seconds
    except BaseException:
        _remove(workdir)
        raise
    known = exact_duration(info)
    if not known and not options.clipped:
        # What the headers said, or a guess: the decoded output is the truth.
        info, known = info.with_duration(outputs[0].info.duration_ms), True
    return Converted(source=info, outputs=outputs, tool_secs=round(tool_secs, 3), source_duration_known=known)
