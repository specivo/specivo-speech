"""The header of an unprobed WAV, AIFF or FLAC file (``core.audio_header``), also a hostile one."""

from __future__ import annotations

import random
import struct
from pathlib import Path

import pytest

from specivo_speech.core import audio_header
from specivo_speech.core.audio_header import Header, parse
from tests import media_samples

HOUR_MS = 3_600_000


def wav(
    tag: int = 1, channels: int = 2, rate: int = 48_000, bits: int = 16, *, riff: bytes = b"RIFF", before: bytes = b""
) -> bytes:
    """The start of a WAV file that declares 4 GB of data."""
    block = channels * bits // 8
    body = struct.pack("<HHIIHH", tag, channels, rate, rate * block, block, bits)
    if tag == 0xFFFE:
        body += struct.pack("<HHIH", 22, bits, 3, 1) + bytes(14)
    head = riff + b"\xff\xff\xff\xff" + b"WAVE" + before
    return head + b"fmt " + struct.pack("<I", len(body)) + body + b"data\xff\xff\xff\xff"


def aiff(kind: bytes = b"", channels: int = 2, bits: int = 16) -> bytes:
    """44.1 kHz; ``kind``: the compression type of an AIFC."""
    rate = struct.pack(">HQ", 16383 + 15, 44_100 << (63 - 15))
    body = struct.pack(">HIH", channels, 1, bits) + rate + (kind + b"\x00\x00" if kind else b"")
    return b"FORM\x00\x00\x00\x00" + (b"AIFC" if kind else b"AIFF") + b"COMM" + struct.pack(">I", len(body)) + body


def flac(samples: int, channels: int = 2, rate: int = 48_000, bits: int = 16) -> bytes:
    packed = rate << 44 | (channels - 1) << 41 | (bits - 1) << 36 | samples
    return b"fLaC\x80\x00\x00\x22" + bytes(10) + packed.to_bytes(8, "big") + bytes(16)


@pytest.mark.parametrize(
    ("head", "codec", "per_sec"),
    [
        (wav(), "pcm_s16le", 192_000),
        (wav(riff=b"RF64"), "pcm_s16le", 192_000),
        (wav(bits=24, channels=1), "pcm_s24le", 144_000),
        (wav(0xFFFE, channels=6), "pcm_s16le", 576_000),
        (wav(3, bits=32), "pcm_f32le", 384_000),
        (wav(7, channels=1, rate=8000, bits=8), "pcm_mulaw", 8000),
        (wav(before=b"bext" + struct.pack("<I", 601) + bytes(602)), "pcm_s16le", 192_000),
        (aiff(), "pcm_s16be", 176_400),
        (aiff(b"sowt"), "pcm_s16le", 176_400),
        (aiff(bits=20), "pcm_s24be", 264_600),
    ],
)
def test_the_length_comes_from_the_size_never_from_what_is_declared(head: bytes, codec: str, per_sec: int) -> None:
    found = parse(head, per_sec * 3600)
    assert found is not None
    assert (found.codec, found.duration_ms) == (codec, HOUR_MS)


def test_compressed_audio_in_a_wav_is_kept_within_bounds() -> None:
    """The header's bytes per second, within what the codec has: ADPCM 4 bits a sample and
    its block headers, GSM 13 kbit/s at 8 kHz, MP3 8 to 320 kbit/s."""
    for tag, declared, secs in (
        (0x11, 4055, 1_600_000 / 4055),
        (0x11, 0, 400),
        (0x02, 4_000_000_000, 320),
        (0x31, 4_000_000_000, 1_600_000 / 1625),
        (0x55, 3000, 1_600_000 / 3000),
        (0x55, 4_000_000_000, 40),
        (0x55, 0, 1600),
    ):
        head = bytearray(wav(tag, channels=1, rate=8000, bits=4))
        head[28:32] = struct.pack("<I", declared)
        found = parse(bytes(head), 1_600_000)
        assert found is not None and found.duration_ms == int(secs * 1000), (tag, declared)


@pytest.mark.parametrize("tag", [0x02, 0x11, 0x31, 0x55])
def test_a_rate_the_codec_does_not_have_is_not_believed(tag: int) -> None:
    """It would make a file count as milliseconds: its size says more."""
    for channels, rate in ((1, 768_000), (1, 4000), (3, 8000)):
        assert parse(wav(tag, channels=channels, rate=rate, bits=4), 60_000) is None
    assert parse(wav(0x31, channels=2, rate=8000, bits=4), 60_000) is None


def test_no_packed_wav_counts_far_less_than_its_size_at_the_admission_rate() -> None:
    size = 1_600_000
    for tag in (0x02, 0x11, 0x31, 0x55):
        for channels in (1, 2):
            for rate in (8000, 16_000, 44_100, 48_000):
                head = bytearray(wav(tag, channels=channels, rate=rate, bits=4))
                head[28:32] = b"\xff" * 4
                found = parse(bytes(head), size)
                assert found is None or found.duration_ms >= size / 16 / 4


def test_flac() -> None:
    hour = 48_000 * 3600
    assert parse(flac(hour), 300_000_000) == Header("flac", "flac", 48_000, 2, HOUR_MS)
    raw = 192_000 * 3600
    short = parse(flac(1), raw)  # declares one sample, holds at least an hour
    assert short is not None and short.duration_ms == HOUR_MS
    unknown = parse(flac(0), raw // 2)  # a stream: half of the uncompressed size
    assert unknown is not None and unknown.duration_ms == HOUR_MS


@pytest.mark.parametrize("fmt", ["wav", "flac"])
def test_files_of_a_real_encoder(tmp_path: Path, fmt: str) -> None:
    data = media_samples.tone(tmp_path / f"a.{fmt}", secs=3, fmt=fmt).read_bytes()
    found = parse(data, len(data))
    assert found is not None
    assert (found.sample_rate, found.channels) == (22_050, 1) and abs(found.duration_ms - 3000) < 30


@pytest.mark.parametrize(
    "head",
    [
        b"",
        b"ID3\x04" + bytes(100),
        b"RIFF",
        wav()[:30],  # cut inside the format
        wav(channels=0),
        wav(channels=65),
        wav(rate=0),
        wav(rate=900_000),
        wav(bits=13),
        wav(tag=0x99),
        wav(before=b"junk\xff\xff\xff\xff"),  # a chunk that ends past the buffer
        aiff(b"xxxx"),
        aiff()[:30],
        flac(1, rate=0),
        flac(1)[:30],
        b"fLaC\x84" + bytes(60),  # another block first
    ],
)
def test_anything_else_is_not_known(head: bytes) -> None:
    assert parse(head, 1_000_000) is None


def test_random_headers_never_raise_and_stay_in_range() -> None:
    rng = random.Random(7)
    for start in (wav(), aiff(b"sowt"), flac(5)):
        for _ in range(2000):
            head = bytearray(start)
            for _ in range(rng.randint(1, 8)):
                head[rng.randrange(8, len(head))] = rng.randrange(256)
            found = parse(bytes(head), rng.choice((0, 1, 10_000_000_000)))
            assert found is None or (1 <= found.channels <= 64 and found.duration_ms >= 0)


def test_only_the_head_is_read() -> None:
    late = wav(before=b"junk" + struct.pack("<I", audio_header.HEAD_BYTES) + bytes(audio_header.HEAD_BYTES))
    assert parse(late, len(late)) is None
