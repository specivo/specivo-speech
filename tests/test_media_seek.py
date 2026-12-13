"""Clips of audio that starts before the picture, or before another audio stream: opened at the clip's
start, ffmpeg goes to the first keyframe, and what was before it would be missing (``media.seek``).
Positions are checked by content. Real ffmpeg on synthetic recordings; no database."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from specivo_speech.core import conversions
from specivo_speech.media import packets, seek, start
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import Converted, convert
from specivo_speech.media.policy import MediaPolicy
from tests import audio_content, media_samples

POLICY = MediaPolicy(threads=2)
CLOSE_MS = 5
# Opus has 6.5 ms of priming, which ffmpeg 7 leaves in WebM: a whole output starts with it, and a clip
# that is opened further on does not count it.
CLOSE_OPUS_MS = 9
STARTS = (1, 30, 200, 420, 1200, 1490, 1510, 2000, 5500)
KINDS = [("mp4", "aac"), ("mov", "aac"), ("mkv", "aac"), ("webm", "libopus"), ("ts", "mp2"), ("ts", "aac")]


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory.resolve()


def _input(work: Path, made: Path) -> Path:
    target = work / "input"
    target.write_bytes(made.read_bytes())
    return target


def _convert(source: Path, **options: Any) -> Converted:
    asked = {name: value for name, value in {"preset": "archive", **options}.items() if value is not None}
    return convert(source, source.parent, conversions.parse(asked), POLICY)


def _off(source: Path, starts: tuple[int, ...] = STARTS, **options: Any) -> dict[int, float]:
    """How far each clip is off the whole output, in which the tone starts at second 6 or so."""
    end, close = options.pop("end_ms", 7900), options.pop("close_ms", CLOSE_MS)
    whole = audio_content.onset_ms(audio_content.decode(_convert(source, **options).outputs[0].path), 4000)
    off = {}
    for at in starts:
        made = _convert(source, start_ms=at, end_ms=end, **options).outputs[0].path
        off[at] = audio_content.onset_ms(audio_content.decode(made), max(0, 4000 - at)) + at - whole
    return {at: round(ms, 1) for at, ms in off.items() if abs(ms) > close}


@pytest.mark.parametrize("early", [1.5, 0.4, 0.05])
@pytest.mark.parametrize(("suffix", "codec"), KINDS)
def test_a_clip_before_the_first_picture(work: Path, suffix: str, codec: str, early: float) -> None:
    made = media_samples.filmed(work.parent / f"v.{suffix}", -early, codec=codec, b_frames=3)
    assert _off(_input(work, made), close_ms=CLOSE_OPUS_MS if codec == "libopus" else CLOSE_MS) == {}


def test_one_channel_and_another_format_of_such_a_clip(work: Path) -> None:
    source = _input(work, media_samples.filmed(work.parent / "v.mkv", -1.5, b_frames=3))
    assert _off(source, (30, 1200), channels="split") == {}
    assert _off(source, (30, 1200), preset=None, format={"container": "wav", "codec": "pcm_s16le"}) == {}


def test_a_clip_that_starts_in_a_gap_before_the_first_picture(work: Path) -> None:
    """Opened before the gap, where there is no picture yet: the end of the sound marks the gap."""
    made = media_samples.filmed(work.parent / "v.mkv", -3.0, b_frames=3)
    gap = work.parent / "gap.mkv"
    media_samples._ffmpeg(
        "-i", str(made), "-map", "0", "-c", "copy", "-bsf:a", "noise=drop='between(pts*tb,1,2)'", str(gap)
    )
    assert _off(_input(work, gap), (900, 1200, 1900, 2100), end_ms=10500) == {}


def test_a_clip_that_ffmpeg_opens_right_is_not_read_from_the_beginning(work: Path) -> None:
    source = _input(work, media_samples.filmed(work.parent / "v.mkv", 0.0, b_frames=3))
    info = start.measured(source, media_probe.probe(source, work, POLICY), 0, POLICY)
    timeline = packets.read(source, info, 0, POLICY)
    clip = packets.reading(info, timeline, 3000, 7000)
    assert clip.seek_ms == 3000
    assert seek.checked(clip, start.SourceFile(source, info, None), 0, timeline, POLICY) == clip


def test_wma_is_not_taken_for_missing(work: Path) -> None:
    """Its first packet gives no sound, at the beginning of the file as well."""
    source = _input(work, media_samples.filmed(work.parent / "v.mkv", 0.0, codec="wmav2"))
    info = start.measured(source, media_probe.probe(source, work, POLICY), 0, POLICY)
    timeline = packets.read(source, info, 0, POLICY)
    clip = packets.reading(info, timeline, 3000, 7000)
    assert seek.checked(clip, start.SourceFile(source, info, None), 0, timeline, POLICY) == clip


@pytest.mark.parametrize("suffix", ["mp4", "mkv", "ts"])
def test_a_clip_before_a_late_keyframe(work: Path, suffix: str) -> None:
    made = media_samples.late_keyframe(work.parent / f"v.{suffix}", 0.4)
    assert _off(_input(work, made)) == {}


@pytest.mark.parametrize(("first", "second", "stream"), [(3.0, 0.0, 1), (0.0, 3.0, 0), (3.0, 0.0, 0), (0.0, 3.0, 1)])
@pytest.mark.parametrize("suffix", ["mka", "mp4"])
def test_a_clip_before_another_audio_stream(work: Path, suffix: str, first: float, second: float, stream: int) -> None:
    made = media_samples.second_audio(work.parent / f"a.{suffix}", first, second)
    assert _off(_input(work, made), (1, 1000, 2900, 3100, 5000), stream=stream) == {}
