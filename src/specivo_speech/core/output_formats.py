"""The custom output format of a conversion or an edit: the codecs, and what each may be asked
for. Added in 0.4.0.

A request names a codec and may name its container, sample rate and bit rate. Every value is
looked up in ``CODECS``; a combination that is not in it is refused with the values that are.
Nothing else of a request reaches a command. Values only: no tool, no I/O.

How the table was chosen:

- **One list of bit rates per sample rate**, of all channels together, each valid for one
  channel and for two: with ``channels: keep`` the request does not say how many there are. So
  AAC ends at 6 bits per sample of one channel (the most its frames hold), and MP3 has only the
  rates of its frame header for that sample rate.
- **No lower than an edit can be checked.** Below the lowest rate of each list a tone of 4 kHz
  or a quiet one does not survive the codec, and an edit's beep would fail its check.
- **The lossy codecs start at 16 kHz**, AAC at 22.05 kHz: it pads its last frame of 1024
  samples, which at a lower rate is longer than an edit's length may be off. A frame of MP3 at
  8 kHz spreads sound over 130 ms.
- ``guard_ms``: how far a codec spreads the sound next to a silenced range into it above -80 dBFS
  (``core.edits``). It depends on where in a codec's frame the range starts and ends, so it is
  measured on hundreds of ranges at unrelated positions per file (speech, noise, square waves and
  sines up to -1 dBFS, with and without fades, every rate, the lowest and the highest bit rate),
  with room on top; AAC's follows from its frame (``aac_guard_ms``). The presets have their own
  (``edits.GUARD_MS``). No guard covers everything Opus does in stereo at 32 kbit/s or less: a few
  ranges in a hundred thousand hold a trace just above -80 dBFS after 100 ms and more, and such an
  edit fails its check.

An Opus file is always decoded at 48 kHz, whatever rate it was encoded from: its
``sample_rate`` is the one the encoder gets, which bounds the audio band.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# What a job's stored request and its answer name in place of a preset.
CUSTOM = "custom"


class Codec(StrEnum):
    OPUS = "opus"
    AAC = "aac"
    MP3 = "mp3"
    FLAC = "flac"
    PCM = "pcm_s16le"


class FormatContainer(StrEnum):
    WEBM = "webm"
    OGG = "ogg"
    M4A = "m4a"
    MP3 = "mp3"
    FLAC = "flac"
    WAV = "wav"


@dataclass(frozen=True)
class Rate:
    """What a codec takes at one sample rate. A lossless codec has no bit rates."""

    bitrates_kbps: tuple[int, ...] = ()
    guard_ms: int = 0


@dataclass(frozen=True)
class CodecSpec:
    encoder: str
    containers: tuple[FormatContainer, ...]  # the default first
    rates: Mapping[int, Rate]
    # Of a lossy codec; None: the source's own rate.
    default_rate: int | None = None
    kbps_per_channel: int | None = None  # the default bit rate; None: lossless


_AAC_FRAME = 1024  # samples


def aac_guard_ms(rate: int) -> int:
    """Two frames, rounded up. A frame of AAC is made of a window of two frames' length, so one that
    holds a sample of the kept sound reaches at most that far into the range, whatever the encoder
    does: 1.8 frames were measured (a sine before the range, at the lowest bit rate)."""
    return math.ceil(2 * _AAC_FRAME * 1000 / rate)


_AAC_LOW = (48, 64, 96, 128)
_AAC_HIGH = (64, 96, 128, 160, 192, 256)
_LOSSLESS = {rate: Rate() for rate in (8_000, 16_000, 22_050, 24_000, 32_000, 44_100, 48_000, 96_000)}
_MPEG1 = (48, 64, 96, 128, 160, 192, 256, 320)
_MPEG2 = (48, 64, 96, 128, 160)

CODECS: Mapping[Codec, CodecSpec] = {
    Codec.OPUS: CodecSpec(
        encoder="libopus",
        containers=(FormatContainer.WEBM, FormatContainer.OGG),
        rates={
            16_000: Rate((24, 32, 48, 64), 80),
            24_000: Rate((24, 32, 48, 64, 96), 80),
            48_000: Rate((24, 32, 48, 64, 96, 128), 80),
        },
        default_rate=48_000,
        kbps_per_channel=32,
    ),
    Codec.AAC: CodecSpec(
        encoder="aac",
        containers=(FormatContainer.M4A,),
        rates={
            22_050: Rate(_AAC_LOW, aac_guard_ms(22_050)),
            24_000: Rate(_AAC_LOW, aac_guard_ms(24_000)),
            32_000: Rate((48, 64, 96, 128, 160, 192), aac_guard_ms(32_000)),
            44_100: Rate(_AAC_HIGH, aac_guard_ms(44_100)),
            48_000: Rate(_AAC_HIGH, aac_guard_ms(48_000)),
        },
        default_rate=44_100,
        kbps_per_channel=64,
    ),
    Codec.MP3: CodecSpec(
        encoder="libmp3lame",
        containers=(FormatContainer.MP3,),
        rates={
            16_000: Rate(_MPEG2, 80),
            22_050: Rate(_MPEG2, 60),
            24_000: Rate(_MPEG2, 60),
            32_000: Rate(_MPEG1, 45),
            44_100: Rate(_MPEG1, 35),
            48_000: Rate(_MPEG1, 35),
        },
        default_rate=44_100,
        kbps_per_channel=64,
    ),
    Codec.FLAC: CodecSpec(encoder="flac", containers=(FormatContainer.FLAC,), rates=_LOSSLESS),
    Codec.PCM: CodecSpec(encoder="pcm_s16le", containers=(FormatContainer.WAV,), rates=_LOSSLESS),
}

# The ffmpeg muxer of each container.
MUXER_OF: Mapping[FormatContainer, str] = {c: str(c) for c in FormatContainer} | {FormatContainer.M4A: "mp4"}
ENCODERS = frozenset(spec.encoder for spec in CODECS.values())
MUXERS = frozenset(MUXER_OF.values())


@dataclass(frozen=True)
class CustomFormat:
    """A format from ``CODECS``, as it runs."""

    codec: Codec
    container: FormatContainer
    sample_rate: int | None  # None: the source's (a lossless codec)
    bitrate_kbps: int | None  # of all channels; None: the codec's default per channel, or lossless

    @property
    def spec(self) -> CodecSpec:
        return CODECS[self.codec]

    @property
    def encoder(self) -> str:
        return self.spec.encoder

    @property
    def muxer(self) -> str:
        return MUXER_OF[self.container]

    @property
    def lossy(self) -> bool:
        return self.spec.kbps_per_channel is not None

    @property
    def guard_ms(self) -> int:
        return self.spec.rates[self.sample_rate].guard_ms if self.sample_rate is not None else 0

    def kbps(self, channels: int) -> int | None:
        """The bit rate of an output of ``channels`` channels; None: lossless."""
        per_channel = self.spec.kbps_per_channel
        return self.bitrate_kbps or (per_channel * channels if per_channel is not None else None)

    def to_json(self) -> dict[str, Any]:
        return {
            "container": str(self.container),
            "codec": str(self.codec),
            "bitrate_kbps": self.bitrate_kbps,
            "sample_rate": self.sample_rate,
        }


Problems = list[tuple[str, str]]


def _one_of(values: Mapping[Any, Any] | tuple[Any, ...] | type[StrEnum]) -> str:
    return f"One of {', '.join(str(v) for v in values)}"


def _listed(value: object, values: Mapping[int, Any] | tuple[int, ...]) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value in values


def parse(given: object, name: str, problems: Problems) -> CustomFormat | None:
    """The format with its defaults; ``problems`` gets ``(field, message)`` pairs under
    ``name``, each with the values allowed, and the answer is then None."""
    if not isinstance(given, Mapping):
        problems.append((name, "An object with `codec`."))
        return None
    if given.get("codec") not in tuple(Codec):
        problems.append((f"{name}.codec", f"{_one_of(Codec)}."))
        return None
    codec = Codec(str(given["codec"]))
    spec = CODECS[codec]
    container = given.get("container") or spec.containers[0]
    rate = given.get("sample_rate") if given.get("sample_rate") is not None else spec.default_rate
    kbps = given.get("bitrate_kbps")
    found: Problems = []
    if container not in spec.containers:
        found.append((f"{name}.container", f"{_one_of(spec.containers)} for `{codec}`."))
    if rate is not None and not _listed(rate, spec.rates):
        found.append((f"{name}.sample_rate", f"{_one_of(spec.rates)} for `{codec}`."))
    elif kbps is not None:
        allowed = spec.rates[rate].bitrates_kbps if rate is not None else ()
        if not allowed:
            found.append((f"{name}.bitrate_kbps", f"`{codec}` is not compressed to a bit rate: leave it out."))
        elif not _listed(kbps, allowed):
            found.append((f"{name}.bitrate_kbps", f"{_one_of(allowed)} for `{codec}` at {rate} Hz."))
    if found:
        problems += found
        return None
    return CustomFormat(codec, FormatContainer(str(container)), rate, kbps)
