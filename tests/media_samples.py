"""Synthetic media for the media tests, made with ffmpeg (no real recordings).

Good samples: a small video with a tone, a tone as WAV or Ogg. Hostile samples: HLS
and concat playlists pointing to a local file outside the scratch directory and to a
network address, a file far over the size limit, a truncated MP4, a video without
audio, a Matroska file whose header claims a huge (or just too long) duration, files
whose names lie about their container, a file with more streams than accepted.
"""

from __future__ import annotations

import struct
import subprocess
from pathlib import Path

import pytest

# A documentation address (RFC 5737): never routed.
NETWORK_URL = "http://192.0.2.10/segment.ts"


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *args], check=True, capture_output=True)


def video(target: Path, secs: float = 2.0) -> Path:
    """MPEG-4 video with an AAC stereo tone at 44.1 kHz, in MP4."""
    _ffmpeg(
        "-f", "lavfi", "-i", f"testsrc=size=64x48:rate=10:duration={secs}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={secs}",
        "-ac", "2", "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(target),
    )  # fmt: skip
    return target


def tone(target: Path, secs: float = 1.0, fmt: str = "wav") -> Path:
    codec = {"wav": "pcm_s16le", "ogg": "libvorbis" if _has_encoder("libvorbis") else "flac", "flac": "flac"}[fmt]
    _ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency=300:sample_rate=22050:duration={secs}",
        "-c:a", codec, "-f", fmt, str(target),
    )  # fmt: skip
    return target


def gapped(target: Path, secs: float = 3.0, gap_secs: float = 2.0, fmt: str = "matroska") -> Path:
    """A tone of ``secs`` seconds at 48 kHz whose timestamps jump ``gap_secs`` after the
    first second: its timeline is longer than its samples. ``matroska``: FLAC in
    Matroska (an exact duration); ``mpegts``: AAC in MPEG-TS (an estimated one)."""
    codec = {"matroska": "flac", "mpegts": "aac"}[fmt]
    _ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={secs}",
        "-af", f"asetpts='if(gte(N,48000),PTS+{gap_secs}/TB,PTS)'",
        "-c:a", codec, "-f", fmt, str(target),
    )  # fmt: skip
    return target


def rate_change(target: Path) -> Path:
    """MP3 whose sample rate changes mid-stream: 3 s at 44.1 kHz, then 2 s at 22.05 kHz
    (two files joined byte for byte). ffmpeg rebuilds its filter graph at the change."""
    first, second = target.with_suffix(".a.mp3"), target.with_suffix(".b.mp3")
    for made, rate, secs in ((first, 44100, 3), (second, 22050, 2)):
        _ffmpeg(
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}:duration={secs}",
            "-c:a", "libmp3lame", "-write_xing", "0", "-f", "mp3", str(made),
        )  # fmt: skip
    target.write_bytes(first.read_bytes() + second.read_bytes())
    return target


def _has_encoder(name: str) -> bool:
    found = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, check=True)
    return f" {name} " in found.stdout


def video_without_audio(target: Path) -> Path:
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=32x32:rate=5:duration=1", "-c:v", "mpeg4", "-f", "mp4", str(target))
    return target


def many_streams(target: Path, streams: int) -> Path:
    inputs: list[str] = []
    maps: list[str] = []
    for i in range(streams):
        inputs += ["-f", "lavfi", "-i", f"sine=frequency={200 + 50 * i}:sample_rate=8000:duration=1"]
        maps += ["-map", str(i)]
    _ffmpeg(*inputs, *maps, "-c:a", "flac", "-f", "matroska", str(target))
    return target


def hls_playlist(target: Path, outside: Path) -> Path:
    """An HLS playlist whose segments are a local file outside the scratch directory and
    a network address."""
    target.write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
        f"#EXTINF:2.0,\n{outside.as_uri()}\n#EXTINF:2.0,\n{outside}\n"
        f"#EXTINF:2.0,\n{NETWORK_URL}\n#EXT-X-ENDLIST\n"
    )
    return target


def concat_script(target: Path, outside: Path) -> Path:
    target.write_text(f"ffconcat version 1.0\nfile '{outside}'\nfile '{NETWORK_URL}'\n")
    return target


def truncated(source: Path, target: Path, keep: int = 3000) -> Path:
    """The first bytes of an MP4 (no index): a broken download."""
    target.write_bytes(source.read_bytes()[:keep])
    return target


def claiming_duration(target: Path, claimed_secs: float, real_secs: float = 1.0) -> Path:
    """Matroska with ``real_secs`` of FLAC whose header claims ``claimed_secs``."""
    _ffmpeg("-f", "lavfi", "-i", f"sine=frequency=300:sample_rate=16000:duration={real_secs}", "-c:a", "flac",
            str(target))  # fmt: skip
    data = bytearray(target.read_bytes())
    at = data.find(b"\x44\x89\x88")  # Segment Info, Duration: an 8-byte float in milliseconds
    if at < 0:
        raise pytest.skip.Exception("this ffmpeg writes no Matroska duration element to patch")
    data[at + 3 : at + 11] = struct.pack(">d", claimed_secs * 1000.0)
    target.write_bytes(bytes(data))
    return target


def vbr_mp3(target: Path) -> Path:
    """MP3 without a Xing header: 8 s of noise (high bit rate), then 24 s of silence
    (low). ffprobe estimates the duration from the first frames' bit rate: about 25 s
    for 32 s of audio."""
    _ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=8:a=0.5:r=44100",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
        "-filter_complex", "[1]atrim=0:24[s];[0][s]concat=n=2:v=0:a=1",
        "-c:a", "libmp3lame", "-q:a", "9", "-write_xing", "0", "-f", "mp3", str(target),
    )  # fmt: skip
    return target


def adts_aac(target: Path, secs: float = 3.0) -> Path:
    """Raw AAC (ADTS): no header states the duration."""
    _ffmpeg("-f", "lavfi", "-i", f"sine=frequency=300:duration={secs}", "-c:a", "aac", "-f", "adts", str(target))
    return target


def has_encoder(name: str) -> bool:
    return _has_encoder(name)


CLICK_MS = 1000


def click(target: Path, fmt: str) -> Path:
    """3 s of a faint noise floor at 48 kHz with a 10 ms tone burst at ``CLICK_MS`` of the
    audio: where an edit and the recognition audio put that moment. ``m4a``: AAC in MP4
    (encoder priming, trimmed by the MP4 edit list); ``mp3``: LAME (its priming, in the
    gapless header); ``ogg``: Opus (its pre-skip); ``delayed``: an MPEG-4 video with the
    AAC audio starting 500 ms after the picture."""
    at = CLICK_MS / 1000
    # A faint noise floor (-66 dBFS) keeps a lossy encoder's bit rate up: a near-empty file
    # would make the size bound of the time budget shorter than the audio.
    burst = f"aevalsrc='if(between(t,{at},{at + 0.01}),0.9*sin(2*PI*1000*t),0.0005*(2*random(0)-1))':s=48000:d=3"
    if fmt == "delayed":
        _ffmpeg(
            "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=3.5",
            "-itsoffset", "0.5", "-f", "lavfi", "-i", burst,
            "-map", "0:v", "-map", "1:a", "-c:v", "mpeg4", "-c:a", "aac", "-f", "mp4", str(target),
        )  # fmt: skip
        return target
    codec, muxer = {"m4a": ("aac", "mp4"), "mp3": ("libmp3lame", "mp3"), "ogg": ("libopus", "ogg")}[fmt]
    _ffmpeg("-f", "lavfi", "-i", burst, "-c:a", codec, "-f", muxer, str(target))
    return target


def voice(target: Path, kbps: int = 8, talk_secs: float = 20.0, silence_secs: float = 0.0) -> Path:
    """A voice message in Opus (the suffix names the container, ``.ogg`` or ``.webm``):
    a buzzing tone that comes and goes like speech, then digital silence."""
    buzz = "(0.3*sin(2*PI*150*t)+0.2*sin(2*PI*450*t)+0.05*(2*random(0)-1))*(0.5+0.5*sin(2*PI*3*t))"
    total = talk_secs + silence_secs
    _ffmpeg(
        "-f", "lavfi", "-i", f"aevalsrc='if(lt(t,{talk_secs}),{buzz},0)':s=16000:d={total}",
        "-c:a", "libopus", "-application", "voip", "-b:a", f"{kbps}k", str(target),
    )  # fmt: skip
    return target


def discontinuous(source: Path, target: Path, talk_secs: float) -> Path:
    """``voice`` as a sender with discontinuous transmission writes it: after ``talk_secs``
    one packet in 400 ms (20 of 20 ms), the others left out."""
    kept = f"noise=drop='gt(n,{round(talk_secs * 50)})*gt(mod(n,20),0)'"
    _ffmpeg("-i", str(source), "-c", "copy", "-bsf:a", kept, str(target))
    return target


def unstated_length(source: Path, target: Path) -> Path:
    """The same packets in a WebM written to a pipe, as a browser records: no duration."""
    made = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(source), "-c", "copy", "-f", "webm", "-live", "1", "pipe:1"],
        check=True,
        capture_output=True,
    )
    target.write_bytes(made.stdout)
    return target


def jump(target: Path, gap_secs: int) -> Path:
    """Two seconds of Opus whose timestamps jump ``gap_secs`` in the middle: a few
    kilobytes that claim hours."""
    _ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
        "-af", f"asetpts='if(gte(N,48000),PTS+{gap_secs}/TB,PTS)'", "-c:a", "libopus", str(target),
    )  # fmt: skip
    return target


def amr(target: Path, secs: int, wide: bool = False) -> Path:
    """AMR at its lowest rate (4.75 kbit/s; ``wide``: AMR-WB at 6.6), frame by frame: no
    encoder needed. The frames' bits are random, so it sounds like nothing."""
    import random

    bits = random.Random(7)
    magic, size = (b"#!AMR-WB\n", 17) if wide else (b"#!AMR\n", 12)
    target.write_bytes(magic + b"".join(b"\x04" + bits.randbytes(size) for _ in range(secs * 50)))
    return target


def encoded_tone(target: Path, codec: str, secs: float = 3.0) -> Path:
    """A 16 kHz tone in ``codec``, in the container of the suffix."""
    _ffmpeg("-f", "lavfi", "-i", f"sine=frequency=300:sample_rate=16000:duration={secs}", "-c:a", codec, str(target))
    return target
