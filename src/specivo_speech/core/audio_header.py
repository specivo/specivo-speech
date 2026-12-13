"""What the first bytes of an uncompressed or lossless upload say: rate, channels, length.

The API never runs a media tool, so a file is probed only once a media worker had it. For
WAV (RIFF, RF64 and BW64), AIFF and FLAC the header at the start of the content is enough to
size a conversion's outputs (``core.output_sizes``); the type is recognised by content, never
by the client's file name or content type. ``parse`` reads a buffer of at most
``HEAD_BYTES`` and nothing else.

The bytes are a client's, so a header is never trusted about how much follows:

- WAV and AIFF: the length is the file's size over the bytes per second, whatever the
  declared size of the data is;
- compressed audio in a WAV: the size over the bytes per second of its codec, as far as the
  header names them; a rate or a channel count that the codec does not have is not believed.
  So it never counts with less than a quarter of what its size says at 128 kbit/s;
- FLAC: the declared sample count, but at least what the file's size holds uncompressed
  (FLAC is never larger than the samples).

Anything not recognised, incomplete or out of range is None: the caller estimates from the
size, and the media worker's probe replaces either estimate.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

# How much of a file is looked at: a WAV may hold a broadcast chunk before its format.
HEAD_BYTES = 64 * 1024

_RATES = range(1_000, 768_001)
_MAX_CHANNELS = 64
# How small FLAC makes speech when its header does not say how many samples there are.
_FLAC_SHARE = 0.5

_WAV_PCM = {8: "pcm_u8", 16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_s32le"}
_WAV_FLOAT = {32: "pcm_f32le", 64: "pcm_f64le"}
# Format tags whose bytes per second follow from the rate and the channels.
_WAV_LAW = {6: "pcm_alaw", 7: "pcm_mulaw"}
# Compressed audio in a WAV: its bytes per second are the header's, within what the codec has.
_ADPCM = {0x02: "adpcm_ms", 0x11: "adpcm_ima_wav"}
_GSM = 0x31
_MP3 = 0x55
_PACKED_RATES = range(8_000, 48_001)
_MP3_PER_SEC = (1_000, 40_000)  # 8 to 320 kbit/s
_WAV_EXTENSIBLE = 0xFFFE
_AIFC = {b"fl32": ("pcm_f32be", 32), b"fl64": ("pcm_f64be", 64), b"alaw": ("pcm_alaw", 8), b"ulaw": ("pcm_mulaw", 8)}


@dataclass(frozen=True)
class Header:
    container: str
    codec: str  # as a probe names it
    sample_rate: int
    channels: int
    duration_ms: int

    def media(self) -> dict[str, Any]:
        """In the form of a stored probe (``files.media``), for ``core.output_sizes``."""
        stream = {"index": 0, "codec": self.codec, "sample_rate": self.sample_rate, "channels": self.channels}
        return {"container": self.container, "duration_ms": self.duration_ms, "audio_streams": [stream]}


def parse(head: bytes, size: int) -> Header | None:
    """The header at the start of a file of ``size`` bytes, or None."""
    head = head[:HEAD_BYTES]
    if head[:4] in (b"RIFF", b"RF64", b"BW64") and head[8:12] == b"WAVE":
        return _wav(head, size)
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return _aiff(head, size)
    if head[:4] == b"fLaC":
        return _flac(head, size)
    return None


def _header(container: str, codec: str, shape: tuple[int, int], secs: float) -> Header | None:
    rate, channels = shape
    if rate not in _RATES or not 1 <= channels <= _MAX_CHANNELS:
        return None
    return Header(container, codec, rate, channels, int(secs * 1000))


def _chunks(head: bytes, order: str) -> Iterator[tuple[bytes, bytes]]:
    """The chunks of a RIFF or IFF file that start inside ``head``."""
    at = 12
    while at + 8 <= len(head):
        length = int.from_bytes(head[at + 4 : at + 8], "little" if order == "<" else "big")
        yield head[at : at + 4], head[at + 8 : at + 8 + length]
        at += 8 + length + length % 2  # a chunk of odd length is padded


def _wav(head: bytes, size: int) -> Header | None:
    body = next((body for name, body in _chunks(head, "<") if name == b"fmt "), b"")
    if len(body) < 16:
        return None
    tag, channels, rate, per_sec, _, bits = (
        int.from_bytes(body[start:end], "little")
        for start, end in ((0, 2), (2, 4), (4, 8), (8, 12), (12, 14), (14, 16))
    )
    if tag == _WAV_EXTENSIBLE and len(body) >= 26:
        tag = int.from_bytes(body[24:26], "little")  # the first bytes of the sub-format
    if tag in _ADPCM or tag in (_GSM, _MP3):
        return _packed(tag, (rate, channels), per_sec, size)
    if tag in _WAV_LAW:
        codec, bits = _WAV_LAW[tag], 8
    else:
        codec = {1: _WAV_PCM, 3: _WAV_FLOAT}.get(tag, {}).get(bits, "")
    return _uncompressed("wav", codec, (rate, channels, bits), size)


def _packed(tag: int, shape: tuple[int, int], per_sec: int, size: int) -> Header | None:
    """ADPCM holds 4 bits a sample and its block headers, GSM 65 bytes for 320 samples; both
    decode at the header's rate. MP3 has a rate of its own."""
    rate, channels = shape
    if rate not in _PACKED_RATES or not 1 <= channels <= (1 if tag == _GSM else 2):
        return None
    if tag == _MP3:
        codec, (least, most) = "mp3", _MP3_PER_SEC
    elif tag == _GSM:
        codec, least, most = "gsm_ms", rate * 65 / 320, rate * 65 / 320
    else:
        codec, least, most = _ADPCM[tag], rate * channels / 2, rate * channels * 5 / 8
    return _header("wav", codec, shape, size / min(most, max(least, per_sec)))


def _uncompressed(container: str, codec: str, shape: tuple[int, int, int], size: int) -> Header | None:
    rate, channels, bits = shape
    if not codec or rate < 1 or channels < 1:
        return None
    return _header(container, codec, (rate, channels), size / (rate * channels * bits / 8))


def _extended(raw: bytes) -> int:
    """An 80-bit IEEE float (the sample rate of an AIFF) as a whole number; 0 out of range."""
    exponent = int.from_bytes(raw[:2], "big") - 16383
    return int.from_bytes(raw[2:10], "big") >> (63 - exponent) if 0 <= exponent < 32 else 0


def _aiff(head: bytes, size: int) -> Header | None:
    body = next((body for name, body in _chunks(head, ">") if name == b"COMM"), b"")
    if len(body) < 18:
        return None
    channels, bits = int.from_bytes(body[:2], "big"), int.from_bytes(body[6:8], "big")
    kind = body[18:22].lower() if head[8:12] == b"AIFC" else b"none"
    if kind in (b"none", b"twos", b"sowt"):
        bits = -(-bits // 8) * 8  # samples are stored in whole bytes
        codec = f"pcm_s{bits}{'le' if kind == b'sowt' else 'be'}" if bits in (8, 16, 24, 32) else ""
    else:
        codec, bits = _AIFC.get(kind, ("", 8))
    return _uncompressed("aiff", codec, (_extended(body[8:18]), channels, bits), size)


def _flac(head: bytes, size: int) -> Header | None:
    """STREAMINFO is always the first block: 20 bits of rate, 3 of channels, 5 of sample
    size (the last two less one), 36 of samples per channel (0: not known)."""
    if len(head) < 42 or head[4] & 0x7F != 0:
        return None
    packed = int.from_bytes(head[18:26], "big")
    rate, channels, bits = packed >> 44, (packed >> 41 & 0x7) + 1, (packed >> 36 & 0x1F) + 1
    samples = packed & ((1 << 36) - 1)
    if rate < 1:
        return None
    least = size / (rate * channels * bits / 8)
    secs = max(least, samples / rate) if samples else least / _FLAC_SHARE
    return _header("flac", "flac", (rate, channels), secs)
