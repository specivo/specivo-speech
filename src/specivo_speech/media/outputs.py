"""What a conversion or an edit writes: the format of each output, the encoder's arguments, and
what the outputs of one job may use together. Split out of ``media.convert`` in 0.4.0.

``targets`` resolves the request's preset or custom format (``core.output_formats``) against the
chosen stream: one output, or with ``split`` one mono output per channel of it. Every argument is
a fixed string or an integer from the tables in code or from the probe.

- **WAV** is written with ``-rf64 auto``: 36 bytes are kept free in the header, and a file of more
  than 4 GiB, whose size does not fit in a RIFF header, becomes RF64. Every check here and the
  service's own readers take both.
- **MP3** has a constant bit rate, no ID3 tag (there is no metadata to put in it), and the Xing/LAME
  header with the encoder's delay and padding, so a decoder drops them and a time in the file is the
  time of the sound. LAME fills spare bits of a frame with its name and version; no option of ffmpeg
  stops that.
- **Opus** below 48 kHz: the encoder gets the audio at the rate asked for (``encode_rate``); the file
  is decoded, probed and checked at 48 kHz all the same.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from specivo_speech.core.conversions import MAX_SPLIT_CHANNELS, Channels, Container, Options, Preset
from specivo_speech.core.errors import MediaRefused
from specivo_speech.core.output_formats import Codec, CustomFormat, FormatContainer
from specivo_speech.core.output_sizes import BITRATE_KBPS, RECOGNITION_RATE, kept_rate
from specivo_speech.media.formats import InputGuard, output_guard
from specivo_speech.media.probe import AudioStream
from specivo_speech.media.runner import INPUT, OUTPUT, Arg, ToolLimits

# Leeway for container overhead on top of the encoded size.
_OUTPUT_SLACK_BYTES = 1024 * 1024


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
    # The rate the encoder gets, when it is not the one the file is decoded at (Opus).
    encode_rate: int | None = None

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
    def band_rate(self) -> int:
        """The sample rate that bounds the audio band."""
        return self.encode_rate or self.sample_rate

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


_FASTSTART = ("-movflags", "+faststart")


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
        muxer_options=_FASTSTART,
        rereads_output=True,
    )


def flac(sample_rate: int, channels: int, sample_fmt: str | None) -> OutputFormat:
    return OutputFormat(
        codec="flac",
        encoder="flac",
        muxer="flac",
        extension="flac",
        sample_rate=sample_rate,
        channels=channels,
        sample_fmt=sample_fmt,
    )


_MUXER_OPTIONS = {
    FormatContainer.M4A: _FASTSTART,
    FormatContainer.MP3: ("-id3v2_version", "0", "-write_id3v1", "0", "-write_xing", "1"),
    FormatContainer.WAV: ("-rf64", "auto"),
}


def _custom(fmt: CustomFormat, stream: AudioStream, channels: int) -> OutputFormat:
    """An output of a custom format. A lossless one without a sample rate keeps the source's."""
    rate = fmt.sample_rate or kept_rate(stream.sample_rate)
    opus = fmt.codec == Codec.OPUS
    return OutputFormat(
        codec=str(fmt.codec),
        encoder=fmt.encoder,
        muxer=fmt.muxer,
        extension=str(fmt.container),
        sample_rate=48_000 if opus else rate,
        channels=channels,
        bitrate_kbps=fmt.kbps(channels),
        muxer_options=_MUXER_OPTIONS.get(fmt.container, ()),
        rereads_output=fmt.container == FormatContainer.M4A,
        encode_rate=rate if opus else None,
    )


def output_format(options: Options, stream: AudioStream, channels: int) -> OutputFormat:
    """The format of each output of ``options`` for this source stream."""
    if options.format is not None:
        return _custom(options.format, stream, channels)
    if options.preset == Preset.PLAYBACK:
        return _playback(options.container, channels)
    if options.preset == Preset.PLAYBACK_AAC:
        return _playback_aac(channels)
    if options.preset == Preset.RECOGNITION:
        return flac(RECOGNITION_RATE, 1, "s16")
    return flac(kept_rate(stream.sample_rate), channels, None)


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
    # ``keep``: more channels than the format takes are mixed down, 2 when the source states none.
    count = 1 if options.channels == Channels.MONO else min(stream.channels or 2, options.keeps_up_to)
    return [Target(output_format(options, stream, count))]


# -- the arguments -------------------------------------------------------------------------


def stream_args(stream: int) -> list[Arg]:
    """Read one audio stream of the input and nothing else (no video, subtitles, data,
    metadata or chapters). Shared by conversions and edits."""
    return [
        "-i", INPUT, "-map", f"0:a:{int(stream)}", "-vn", "-sn", "-dn",
        "-map_metadata", "-1", "-map_chapters", "-1",
    ]  # fmt: skip


def encoder_args(fmt: OutputFormat) -> list[Arg]:
    """Encode to ``fmt`` and write it into the output slot. Shared by conversions and edits."""
    args: list[Arg] = ["-ac", str(int(fmt.channels)), "-ar", str(int(fmt.band_rate))]
    if fmt.sample_fmt is not None:
        args += ["-sample_fmt", fmt.sample_fmt]
    args += ["-c:a", fmt.encoder]
    if fmt.bitrate_kbps is not None:
        args += ["-b:a", f"{int(fmt.bitrate_kbps)}k"]
    return [*args, *fmt.encoder_options, *fmt.muxer_options, "-f", fmt.muxer, OUTPUT]


# No encoder or library version in an output: it would tell a client which build decodes.
BITEXACT: tuple[Arg, ...] = ("-fflags", "+bitexact", "-flags:a", "+bitexact")


# -- what the outputs share ----------------------------------------------------------------


@dataclass
class Allowance:
    """What the job's outputs may still use together: bytes written and wall time.
    Each output's own limits are capped by it, so ``split`` cannot multiply them."""

    bytes_left: int
    wall_left: float

    def limits(self, own: ToolLimits, *, output: bool = True) -> ToolLimits:
        """``own`` within what is left. ``output``: the run writes one of the job's outputs, not
        a working file."""
        if self.bytes_left <= 0 or self.wall_left <= 0:
            raise MediaRefused("media_limit_exceeded", "the job's output allowance is used up")
        wall = min(own.wall_secs, self.wall_left)
        return replace(
            own,
            wall_secs=wall,
            cpu_secs=min(own.cpu_secs, int(wall * own.cpu_secs / own.wall_secs) + 1),
            output_bytes=min(own.output_bytes, self.bytes_left) if output else own.output_bytes,
        )

    def spend(self, size: int, seconds: float) -> None:
        self.bytes_left -= size
        self.wall_left -= seconds
