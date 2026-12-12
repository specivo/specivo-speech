"""How large a conversion's or an edit's outputs will be, before they are written.

The API reserves this much of the tenant's storage when it queues the job
(``jobs.reserved_bytes``), until the real files take its place; the media worker replaces it
with the estimate of its own probe before it writes anything (``workers.output_room``). The
estimate is the length of the output times what its format takes per second, and leans to
the high side:

- Opus and AAC: the preset's bit rate per channel, plus a quarter (the rate is a target,
  the encoders pass it on dense audio);
- FLAC: the uncompressed samples. Real FLAC of speech takes about half of that, but its
  size depends on the content and only this is a bound. An archive of a lossless source is
  also never much larger than the source itself, whole: the smaller of the two counts.

Length, channels, sample rate and codec come from the file's probe, or before it from the
header of a WAV, AIFF or FLAC file (``core.audio_header``). Any other file nobody probed yet
counts as 48 kHz stereo of 16 bits, as long as its size says at ``ADMISSION_AUDIO_KBPS``:
only a **guess** (``Estimate.guess``), which admission never lets stand in the way of a job
that may fit. An edit that keeps the source's format (``same``) counts as large as its
source then. An edit's cuts are not subtracted.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from specivo_speech.core import edits
from specivo_speech.core.conversions import MAX_SPLIT_CHANNELS, Channels, Options, Preset

# The target bit rate of the lossy presets, per channel.
BITRATE_KBPS = {Preset.PLAYBACK: 32, Preset.PLAYBACK_AAC: 64}
# The archive keeps the source's rate up to this; a source that states none gets 48 kHz.
ARCHIVE_MAX_RATE = 192_000
ARCHIVE_DEFAULT_RATE = 48_000
RECOGNITION_RATE = 16_000

# Headers and container overhead of one output.
_OVERHEAD_BYTES = 16 * 1024
_LOSSY_MARGIN = 1.25

# Sources of at most 16 bits: their archive is 16-bit FLAC. From anything wider (decoded
# lossy audio included) the FLAC encoder writes 24 bits.
_SIXTEEN_BIT_PREFIXES = ("pcm_s16", "pcm_u8", "pcm_s8", "pcm_alaw", "pcm_mulaw", "adpcm_", "gsm", "amr")


# Sources whose archive is about as large as they are: the samples as they were, or packed
# by a codec of FLAC's kind (another encoder's setting may make a little difference).
_LOSSLESS_PREFIXES = ("pcm_s", "pcm_u", "pcm_f", "flac", "alac")
_PACKED = ("flac", "alac")
_LOSSLESS_MARGIN = 1.15


def sixteen_bit(codec: str | None) -> bool:
    return codec is not None and codec.startswith(_SIXTEEN_BIT_PREFIXES)


@dataclass(frozen=True)
class Estimate:
    """The expected bytes; ``guess``: from the size of a file of unknown format."""

    bytes: int
    guess: bool = False


@dataclass(frozen=True)
class Source:
    """What is known of the input: its length (an estimate until probed), its size, and its
    probe (``files.media``) or header (``audio_header.Header.media``)."""

    audio_ms: int | None
    size: int | None = None
    media: Mapping[str, Any] | None = None

    def stream(self, index: int) -> Mapping[str, Any]:
        """The chosen audio stream as probed; empty when not known."""
        streams = (self.media or {}).get("audio_streams")
        if not isinstance(streams, list) or index >= len(streams) or not isinstance(streams[index], Mapping):
            return {}
        return streams[index]


def _number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _channels(options: Options, source: int | None) -> int:
    """The channels of all outputs together (``split``: one mono output per channel)."""
    if options.preset == Preset.RECOGNITION and options.channels != Channels.SPLIT:
        return 1
    if options.channels == Channels.MONO:
        return 1
    many = options.channels == Channels.SPLIT or options.preset == Preset.ARCHIVE
    return min(source or 2, MAX_SPLIT_CHANNELS if many else 2)


def _bytes_per_sec(options: Options, stream: Mapping[str, Any]) -> float:
    """Of one channel."""
    if options.preset in BITRATE_KBPS:
        return BITRATE_KBPS[options.preset] * 125 * _LOSSY_MARGIN
    if options.preset == Preset.RECOGNITION:
        return RECOGNITION_RATE * 2
    rate = min(_number(stream.get("sample_rate")) or ARCHIVE_DEFAULT_RATE, ARCHIVE_MAX_RATE)
    codec = _text(stream.get("codec"))
    return rate * (2 if codec is None or sixteen_bit(codec) else 3)


def _lossless_cap(options: Options, stream: Mapping[str, Any], size: int | None) -> float:
    """The most an archive of a lossless source takes. One file per channel (``split``) loses
    what a packed source saved on channels that are alike: up to a whole copy each."""
    codec = _text(stream.get("codec")) or ""
    if options.preset != Preset.ARCHIVE or not size or not codec.startswith(_LOSSLESS_PREFIXES):
        return math.inf
    copies = _number(stream.get("channels")) or 2
    return size * _LOSSLESS_MARGIN * (copies if options.channels == Channels.SPLIT and codec in _PACKED else 1)


def conversion_bytes(options: Options, source: Source) -> int:
    """The expected size of a conversion's outputs together."""
    length = source.audio_ms or 0
    if options.end_ms is not None:
        length = min(length, options.end_ms)
    length = max(0, length - (options.start_ms or 0))
    stream = source.stream(options.stream)
    channels = _channels(options, _number(stream.get("channels")))
    outputs = channels if options.channels == Channels.SPLIT else 1
    samples = length / 1000 * channels * _bytes_per_sec(options, stream)
    return int(min(samples, _lossless_cap(options, stream, source.size))) + outputs * _OVERHEAD_BYTES


def edit_bytes(options: edits.EditOptions, source: Source) -> int:
    """The expected size of an edit's output."""
    stream = source.stream(options.stream)
    if options.output.preset == edits.SAME and not stream:
        return (source.size or 0) + _OVERHEAD_BYTES
    container = _text((source.media or {}).get("container"))
    chosen = edits.resolve(options.output, _text(stream.get("codec")), container)
    if not stream:
        return conversion_bytes(chosen, source)
    return conversion_bytes(chosen, Source(source.audio_ms, source.size, {"audio_streams": [stream]}))


def conversion(options: Options, source: Source) -> Estimate:
    return Estimate(conversion_bytes(options, source), guess=not source.stream(options.stream))


def edit(options: edits.EditOptions, source: Source) -> Estimate:
    return Estimate(edit_bytes(options, source), guess=not source.stream(options.stream))
