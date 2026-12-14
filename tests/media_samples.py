"""Synthetic media for the media tests, made with ffmpeg (no real recordings).

Good samples: a small video with a tone, a tone as WAV or Ogg. Hostile samples: HLS
and concat playlists pointing to a local file outside the scratch directory and to a
network address, a file far over the size limit, a truncated MP4, a video without
audio, a Matroska file whose header claims a huge (or just too long) duration, files
whose names lie about their container, a file with more streams than accepted.
"""

from __future__ import annotations

import re
import shutil
import struct
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

# A documentation address (RFC 5737): never routed.
NETWORK_URL = "http://192.0.2.10/segment.ts"


def _ffmpeg_is_8_0() -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    shown = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, check=False).stdout
    return re.match(r"ffmpeg version n?8\.0\b", shown) is not None


# ffmpeg 8.0 (7.1 and 8.1 do not): at the end of a file with Opus in WebM or Matroska it writes "Error
# parsing Opus packet header", so undamaged audio counts as damaged and starts up to 7 ms later; a clip
# over a change of the sample rate is refused. The images have 7.1, and the CI job ``test-media`` runs
# the media tests on it, without those of the media job.
FFMPEG_8_0 = pytest.mark.xfail(_ffmpeg_is_8_0(), reason="known differences of ffmpeg 8.0", strict=False)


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
    return claim(target, claimed_secs)


def claim(target: Path, claimed_secs: float) -> Path:
    """Make the header of a Matroska file claim ``claimed_secs``."""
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


def talks(target: Path, *parts: tuple[float, int]) -> Path:
    """Opus of tones one after another, each of ``(seconds, frequency)``; a frequency of 0 is
    a stretch whose packets were never sent: a gap in the timestamps."""
    total, expression, dropped, at = sum(secs for secs, _ in parts), "0", [], 0.0
    for secs, hertz in parts:
        if hertz:
            expression = f"if(between(t,{at},{at + secs}),0.4*sin(2*PI*{hertz}*t),{expression})"
        else:
            dropped.append(f"between(n,{round(at * 50)},{round((at + secs) * 50)})")
        at += secs
    full = target.with_name(f"full-{target.name}")
    _ffmpeg(
        "-f", "lavfi", "-i", f"aevalsrc='{expression}':s=48000:d={total}", "-c:a", "libopus", "-b:a", "12k", str(full)
    )
    _ffmpeg("-i", str(full), "-c", "copy", "-bsf:a", f"noise=drop='{'+'.join(dropped) or '0'}'", str(target))
    return target


def clock_set_back(source: Path, at_secs: float, back_secs: float) -> Path:
    """Make the clock of a WebM go back ``back_secs`` in the cluster at ``at_secs``."""
    data = bytearray(source.read_bytes())
    at = moved = 0
    while (at := data.find(b"\x1f\x43\xb6\x75", at + 1)) >= 0:
        stamp = data.index(b"\xe7", at + 4, at + 16)  # its Timestamp: milliseconds
        size = data[stamp + 1] & 0x7F
        ms = int.from_bytes(data[stamp + 2 : stamp + 2 + size])
        if ms >= at_secs * 1000:
            data[stamp + 2 : stamp + 2 + size] = (ms - round(back_secs * 1000)).to_bytes(size)
            moved += 1
    assert moved
    source.write_bytes(bytes(data))
    return source


_CONTAINERS = (b"\x18\x53\x80\x67", b"\x1f\x43\xb6\x75", b"\xa0")  # Segment, Cluster, BlockGroup
_BLOCKS = (b"\xa3", b"\xa1")


def _elements(data: bytes) -> Iterator[tuple[bytes, int, int]]:
    """The id, content offset and size of a Matroska file's elements, also of nested ones."""
    at = 0
    while at < len(data):
        id_size = 9 - data[at].bit_length()
        name, at = data[at : at + id_size], at + id_size
        width = 9 - data[at].bit_length()
        size = int.from_bytes(data[at : at + width]) & ((1 << 7 * width) - 1)
        at += width
        yield name, at, size
        if name not in _CONTAINERS:
            at += size


def restamp(source: Path, clock: Callable[[int], int], track: int | None = None) -> Path:
    """Change the timestamp of every packet (of one ``track``, counted from 1) of a Matroska file
    (milliseconds), and nothing else: its header states what it did. Within 32 seconds of where it
    was."""
    data = bytearray(source.read_bytes())
    cluster = 0
    for name, at, size in list(_elements(bytes(data))):
        if name == b"\xe7":
            cluster = int.from_bytes(data[at : at + size])
        elif name in _BLOCKS and track in (None, data[at] & 0x7F):
            was = cluster + int.from_bytes(data[at + 1 : at + 3], signed=True)
            data[at + 1 : at + 3] = (clock(was) - cluster).to_bytes(2, signed=True)
    source.write_bytes(bytes(data))
    return source


def recode(source: Path, target: Path, codec: str, *options: str) -> Path:
    """The audio of ``source`` in another codec, in the container of the suffix."""
    _ffmpeg("-i", str(source), "-c:a", codec, *options, str(target))
    return target


def _boxes(data: bytes | bytearray, *names: bytes) -> list[int]:
    """Where each of these nested MP4 boxes starts."""
    at, end, found = 0, len(data), []
    for name in names:
        while data[at + 4 : at + 8] != name:
            at += int.from_bytes(data[at : at + 4])
            assert at < end, name
        found.append(at)
        at, end = at + 8, at + int.from_bytes(data[at : at + 4])
    return found


def edit_list(source: Path, *kept: tuple[float, float]) -> Path:
    """Keep only these parts (seconds) of a 48 kHz AAC in MP4, as a trimming app does: the
    packets stay in the file, an edit list says what plays."""
    data = bytearray(source.read_bytes())
    *around, at = _boxes(data, b"moov", b"trak", b"edts")
    header = _boxes(data, b"moov", b"mvhd")[-1]
    scale = int.from_bytes(data[header + 20 : header + 24])
    rows = b"".join(
        round((end - start) * scale).to_bytes(4) + round(start * 48_000 + 1024).to_bytes(4) + b"\0\1\0\0"
        for start, end in kept
    )
    edits = (16 + len(rows)).to_bytes(4) + b"elst" + bytes(4) + len(kept).to_bytes(4) + rows
    new = (8 + len(edits)).to_bytes(4) + b"edts" + edits
    old = int.from_bytes(data[at : at + 4])
    data[at : at + old] = new
    for box in around:
        data[box : box + 4] = (int.from_bytes(data[box : box + 4]) + len(new) - old).to_bytes(4)
    total = round(sum(end - start for start, end in kept) * scale).to_bytes(4)
    data[header + 24 : header + 28] = total
    track = _boxes(data, b"moov", b"trak", b"tkhd")[-1]
    data[track + 28 : track + 32] = total
    source.write_bytes(bytes(data))
    return source


def with_picture(audio: Path, target: Path, late_secs: float, secs: float) -> Path:
    """A video of ``secs`` whose audio starts ``late_secs`` after the picture, gaps kept."""
    codec = ("-c:a", "mp2") if target.suffix == ".ts" else ("-c:a", "copy")
    _ffmpeg(
        "-f", "lavfi", "-i", f"color=size=64x64:rate=5:duration={secs}", "-itsoffset", str(late_secs), "-i", str(audio),
        "-map", "0:v", "-map", "1:a", "-c:v", "mpeg2video", *codec, str(target),
    )  # fmt: skip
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


def encoded_tone(target: Path, codec: str, secs: float = 3.0, *options: str, hertz: int = 300) -> Path:
    """A 16 kHz tone in ``codec``, in the container of the suffix."""
    tone = f"sine=frequency={hertz}:sample_rate=16000:duration={secs}"
    _ffmpeg("-f", "lavfi", "-i", tone, "-c:a", codec, *options, str(target))
    return target


def late_audio(target: Path, secs: float, late_secs: float) -> Path:
    """A video whose audio starts ``late_secs`` after the picture."""
    _ffmpeg(
        "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=10:duration={secs + late_secs}",
        "-itsoffset", str(late_secs), "-f", "lavfi", "-i", f"sine=frequency=500:duration={secs}",
        "-c:v", "mpeg4", "-c:a", "aac", str(target),
    )  # fmt: skip
    return target


# What each container holds in the samples below: the picture with B-frames where it can be.
_FILMED = {
    "mp4": ("libx264", "aac"),
    "mov": ("libx264", "pcm_s16le"),
    "mkv": ("libx264", "aac"),
    "webm": ("libvpx", "libopus"),
    "ts": ("libx264", "aac"),
    "avi": ("mpeg4", "libmp3lame"),
}


def filmed(
    target: Path,
    late_secs: float,
    secs: float = 8.0,
    flash_secs: float = 6.0,
    *,
    codec: str | None = None,
    b_frames: int = 2,
    damaged: tuple[int, int | None] = (0, None),
    holes: tuple[int, ...] = (),
) -> Path:
    """A video that turns from black to white at ``flash_secs`` of the picture, with a tone from
    that moment on, over a faint noise. The audio starts ``late_secs`` after the picture, or before
    it when negative. 25 pictures a second. ``damaged``: the first packets of the audio, and those
    from this number on, hold random bytes, and so do the packets ``holes``."""
    suffix = target.suffix[1:]
    picture, usual = _FILMED[suffix]
    first, last = damaged
    single = "".join(f"+eq(n,{at})" for at in holes)
    noise = f"noise=amount='if(lt(n,{first}){single}+gte(n,{last if last is not None else 1_000_000_000}),1,0)'"
    frames = ("-bf", str(b_frames), "-g", "25") if picture == "libx264" else ("-b:v", "100k")
    begins = max(0.0, -late_secs)
    starts = late_secs if suffix != "avi" else 0.0  # ffmpeg's AVI muxer writes no offset
    sounds = f"if(gte(t,{flash_secs - late_secs}),0.5*sin(2*PI*500*t),0.001*(2*random(0)-1))"
    _ffmpeg(
        "-itsoffset", str(begins), "-f", "lavfi", "-i",
        f"color=black:size=64x64:rate=25:duration={secs},drawbox=c=white:t=fill:enable='gte(t,{flash_secs})'",
        "-itsoffset", str(starts + begins), "-f", "lavfi", "-i", f"aevalsrc='{sounds}':s=48000:d={secs - late_secs}",
        "-map", "0:v", "-map", "1:a", "-c:v", picture, *frames, "-c:a", codec or usual,
        *(("-bsf:a", noise) if first or holes or last is not None else ()), str(target),
    )  # fmt: skip
    return start_avi_audio(target, late_secs) if suffix == "avi" else target


def late_keyframe(target: Path, early_secs: float, cut_secs: float = 0.6) -> Path:
    """A ``filmed`` whose audio starts ``early_secs`` first, without the first ``cut_secs`` of the
    picture: it begins with pictures that are no keyframes, and the first one comes a second in."""
    whole = filmed(target.with_name(f"whole{target.suffix}"), -early_secs)
    _ffmpeg("-i", str(whole), "-map", "0", "-c", "copy", "-bsf:v", f"noise=drop='lt(n,{round(cut_secs * 25)})'",
            str(target))  # fmt: skip
    return target


def second_audio(target: Path, first_secs: float, second_secs: float) -> Path:
    """Two audio streams without a picture, that start at these moments: in each a tone from second 6."""
    made = [f"aevalsrc='if(gte(t,{6 - at}),0.5*sin(2*PI*500*t),0.001*(2*random(0)-1))':s=48000:d={8 - at}"
            for at in (first_secs, second_secs)]  # fmt: skip
    _ffmpeg("-itsoffset", str(first_secs), "-f", "lavfi", "-i", made[0], "-itsoffset", str(second_secs), "-f", "lavfi",
            "-i", made[1], "-map", "0", "-map", "1", str(target))  # fmt: skip
    return target


def start_avi_audio(source: Path, late_secs: float) -> Path:
    """State in the header of an AVI how much later its audio starts (``dwStart``)."""
    data = bytearray(source.read_bytes())
    at = data.index(b"strh" + (56).to_bytes(4, "little") + b"auds") + 8
    scale, rate = (int.from_bytes(data[at + i : at + i + 4], "little") for i in (20, 24))
    data[at + 28 : at + 32] = round(late_secs * rate / scale).to_bytes(4, "little")
    source.write_bytes(bytes(data))
    return source


def flash_ms(source: Path, rate: int = 25) -> float:
    """When the picture of a ``filmed`` turns white, counted from the start of the file."""
    seen = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:v",
         "-vf", "scale=2:2,format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    return next(at for at in range(len(seen) // 4) if seen[at * 4] > 128) * 1000 / rate


def film(audio: Path, target: Path, late_secs: float, secs: float) -> Path:
    """The packets of ``audio`` as they are (in MPEG-TS Opus becomes MP2) under a still picture of
    ``secs``, from ``late_secs`` on."""
    again = target.suffix == ".ts" and audio.suffix == ".webm"
    _ffmpeg(
        "-f", "lavfi", "-i", f"testsrc=size=64x64:rate=10:duration={secs}",
        "-itsoffset", "0" if target.suffix == ".avi" else str(late_secs), "-i", str(audio),
        "-map", "0:v", "-map", "1:a", "-c:v", "libvpx" if target.suffix == ".webm" else "mpeg4",
        "-c:a", "mp2" if again else "copy", str(target),
    )  # fmt: skip
    return start_avi_audio(target, late_secs) if target.suffix == ".avi" else target


def with_cover(audio: Path, target: Path) -> Path:
    """The audio with a cover picture, which probes as a video stream."""
    cover = target.with_suffix(".jpg")
    _ffmpeg("-f", "lavfi", "-i", "color=red:size=64x64", "-frames:v", "1", str(cover))
    _ffmpeg("-i", str(audio), "-i", str(cover), "-map", "0", "-map", "1", "-c", "copy", "-copyts",
            "-disposition:v", "attached_pic", str(target))  # fmt: skip
    return target


def with_subtitles(audio: Path, target: Path) -> Path:
    """The audio, two seconds late, with a subtitle from the start."""
    lines = target.with_suffix(".srt")
    lines.write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n")
    _ffmpeg("-itsoffset", "2", "-i", str(audio), "-i", str(lines), "-map", "0:a", "-map", "1", "-c:a", "copy",
            "-c:s", "srt", str(target))  # fmt: skip
    return target


def with_early_subtitles(target: Path, early_secs: float) -> Path:
    """A ``filmed`` without an offset and a subtitle that starts before both, all in Matroska."""
    film, lines = filmed(target.with_name("film.mkv"), 0.0), target.with_suffix(".srt")
    lines.write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n")
    _ffmpeg("-itsoffset", str(early_secs), "-i", str(film), "-i", str(lines), "-map", "0", "-map", "1", "-c", "copy",
            "-c:s", "srt", str(target))  # fmt: skip
    return target


def joined(target: Path, late_secs: float, rates: tuple[int, ...], secs: float = 8.0) -> Path:
    """Recordings in MPEG-TS joined end to end, each ``secs`` long with audio of another sample rate
    that starts ``late_secs`` after the picture: a tone in its last two seconds."""
    parts = []
    for at, rate in enumerate(rates):
        part = target.with_name(f"part-{at}.ts")
        sound = f"aevalsrc='if(gte(t,{secs - 2 - late_secs}),0.5*sin(2*PI*500*t),0)':s={rate}:d={secs - late_secs}"
        _ffmpeg(
            "-f", "lavfi", "-i", f"testsrc=size=64x64:rate=25:duration={secs}", "-itsoffset", str(late_secs),
            "-f", "lavfi", "-i", sound, "-map", "0:v", "-map", "1:a", "-c:v", "mpeg2video", "-c:a", "aac", str(part),
        )  # fmt: skip
        parts.append(part.read_bytes())
    target.write_bytes(b"".join(parts))
    return target


def two_audio_streams(target: Path, late_secs: float) -> Path:
    """Two tones of 5 and 3 seconds, the second ``late_secs`` after the first."""
    _ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=300:duration=5", "-itsoffset", str(late_secs),
        "-f", "lavfi", "-i", "sine=frequency=800:duration=3", "-map", "0", "-map", "1", "-c:a", "flac", str(target),
    )  # fmt: skip
    return target
