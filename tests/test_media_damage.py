"""Audio that starts after the picture (``media.start``) in files that are damaged, joined, or that
ffmpeg itself counts from another moment: the silence before the audio is written once, whatever the
first packets hold. Positions are checked by content. Real ffmpeg on synthetic recordings; no
database."""

from __future__ import annotations

from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.core import conversions, edits
from specivo_speech.media import packets, start
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import Converted, convert
from specivo_speech.media.edit import edit
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import prepare_recognition
from tests import audio_content, media_samples

POLICY = MediaPolicy(threads=2)
CLOSE_MS = 8
# The codecs a damaged packet of which gives no frame, and a container that holds each.
CODECS = [("mp4", "aac"), ("mkv", "aac"), ("ts", "aac"), ("mkv", "ac3"), ("ts", "eac3"), ("ts", "mp2"), ("mkv", "mp3")]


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
    return convert(source, source.parent, conversions.parse({"preset": "archive", **options}), POLICY)


def _copied(source: Path) -> Path:
    return prepare_recognition(source, source.parent, POLICY).path


def _converted(source: Path) -> Path:
    return _convert(source).outputs[0].path


def _edited(source: Path) -> Path:
    ask = {"operations": [{"start_ms": 10, "end_ms": 110}], "output": {"preset": "archive"}}
    return edit(source, source.parent, edits.parse(ask), POLICY).output.path


def _split(source: Path) -> Path:
    return _convert(source, channels="split").outputs[0].path


EVERY = pytest.mark.parametrize("make", [_copied, _converted, _edited])


def _onset(audio: Path, after_ms: int = 0) -> float:
    return audio_content.onset_ms(audio_content.decode(audio), after_ms)


# -- damaged packets -------------------------------------------------------------------------------


@EVERY
@pytest.mark.parametrize("damaged", [1, 8])
@pytest.mark.parametrize(("suffix", "codec"), CODECS)
def test_damaged_first_packets_keep_the_silence(
    work: Path, suffix: str, codec: str, damaged: int, make: Callable[[Path], Path]
) -> None:
    codec = {"mp3": "libmp3lame"}.get(codec, codec)
    made = media_samples.filmed(work.parent / f"v.{suffix}", 0.25, codec=codec, damaged=(damaged, None))
    assert abs(_onset(make(_input(work, made)), 1000) - 6000) <= CLOSE_MS


@EVERY
@pytest.mark.parametrize("suffix", ["mkv", "ts"])
def test_damaged_first_packets_without_an_offset(work: Path, suffix: str, make: Callable[[Path], Path]) -> None:
    """The picture still says when the audio that is left starts. The same file without damage is the
    measure: in some containers the sound is behind the picture by the priming (1024 samples)."""
    whole = _onset(_converted(_input(work, media_samples.filmed(work.parent / f"w.{suffix}", 0.0))), 1000)
    made = media_samples.filmed(work.parent / f"v.{suffix}", 0.0, damaged=(8, None))
    assert min(abs(whole - at) for at in (6000, 6021)) <= CLOSE_MS
    assert abs(_onset(make(_input(work, made)), 1000) - whole) <= CLOSE_MS


@EVERY
@pytest.mark.parametrize(("late", "damaged"), [(0.25, 1), (2.0, 8)])
def test_damaged_first_packets_of_a_long_recording(
    work: Path, late: float, damaged: int, make: Callable[[Path], Path]
) -> None:
    """An error of the whole offset is a small share of the length."""
    made = media_samples.filmed(work.parent / "v.mp4", late, secs=400, flash_secs=390, damaged=(damaged, None))
    assert abs(_onset(make(_input(work, made)), 3000) - 390_000) <= CLOSE_MS


@pytest.mark.parametrize("start_ms", [0, 100, 260, 300, 3000])
def test_clips_of_a_damaged_start(work: Path, start_ms: int) -> None:
    """Also one that starts between the first packet and the first that decodes."""
    made = media_samples.filmed(work.parent / "v.mkv", 0.25, damaged=(8, None))
    done = _convert(_input(work, made), start_ms=start_ms, end_ms=7000)
    assert abs(_onset(done.outputs[0].path, 1000) + start_ms - 6000) <= CLOSE_MS


@pytest.mark.parametrize("start_ms", [0, 100, 150, 200, 1000])
def test_clips_that_start_between_damaged_packets(work: Path, start_ms: int) -> None:
    """Opened at its start, the clip would begin with the first packet that decodes."""
    source = _input(work, media_samples.filmed(work / "in.mp4", 0.05, codec="mp3", holes=(1, 2, 4, 5, 7, 8, 10, 11)))
    done = _convert(source, start_ms=start_ms, end_ms=7000)
    assert _onset(done.outputs[0].path, 4000) == pytest.approx(6000 - start_ms, abs=CLOSE_MS)


@EVERY
@pytest.mark.parametrize("holes", [(1, 2, 4, 5), (1, 4)])
def test_a_short_first_frame_before_damaged_packets(
    work: Path, holes: tuple[int, ...], make: Callable[[Path], Path]
) -> None:
    """The resampler of the recognition copy gives nothing of 47 samples, and starts with the next frame."""
    made = media_samples.filmed(work.parent / "v.mkv", 0.25, codec="mp3", holes=holes)
    source = _input(work, made)
    assert _onset(make(source)) == pytest.approx(6000, abs=CLOSE_MS)


HOLES = [(), (1, 4, 7), (0, 1, 2), (6, 10), (0, 3, 5, 6, 12)]


@media_samples.FFMPEG_8_0
@pytest.mark.parametrize("holes", HOLES)
@pytest.mark.parametrize(
    ("suffix", "codec"),
    [*CODECS, ("ts", "ac3"), ("mkv", "flac"), ("mp4", "alac"), ("webm", "libopus"), ("ts", "libopus"), ("mkv", "wmav2"),
     ("mkv", "adpcm_ms"), ("mkv", "pcm_s16le"), ("mkv", "pcm_alaw")],
)  # fmt: skip
def test_every_decoder_tells_of_damage(work: Path, suffix: str, codec: str, holes: tuple[int, ...]) -> None:
    """Whatever this ffmpeg's decoder writes (or does not), audio that damage took off its timestamps
    is seen to be damaged, and audio without damage is not."""
    source = _input(work, media_samples.filmed(work.parent / f"v.{suffix}", 0.0, codec=codec, holes=holes))
    file = start.SourceFile(source, media_probe.probe(source, work, POLICY), None)
    frames, damaged = file.first_frames(0, POLICY.probe_limits())
    off = [two.at for one, two in pairwise(frames) if abs(two.at - one.at - one.secs) > 0.005]
    assert damaged if off else True
    assert holes or not (damaged or off)


@pytest.mark.parametrize("make", [_copied, _converted, _edited])
@pytest.mark.parametrize(
    ("suffix", "codec", "holes"),
    [("mkv", "mp3", (1, 3, 5, 8, 10, 12)), ("webm", "libopus", (6, 10)), ("mkv", "libopus", (4, 7, 10, 11, 12, 14)),
     ("mp4", "aac", (3, 5, 8)), ("mkv", "flac", (2, 4))],
)  # fmt: skip
def test_damaged_packets_after_the_first_without_an_offset(
    work: Path, suffix: str, codec: str, holes: tuple[int, ...], make: Callable[[Path], Path]
) -> None:
    whole = _onset(_converted(_input(work, media_samples.filmed(work.parent / f"w.{suffix}", 0.0, codec=codec))), 1000)
    made = media_samples.filmed(work.parent / f"v.{suffix}", 0.0, codec=codec, holes=holes)
    assert abs(_onset(make(_input(work, made)), 1000) - whole) <= CLOSE_MS


@EVERY
@pytest.mark.parametrize("late", [0.0, 0.05, 2.0])
def test_a_damaged_end_is_no_worse_with_an_offset(work: Path, late: float, make: Callable[[Path], Path]) -> None:
    """The last 15 packets of 20 seconds give no sound."""
    last = round((20 - late) * 48_000 / 1024) + 1 - 15
    made = media_samples.filmed(work.parent / "v.mp4", late, secs=20, damaged=(0, last))
    audio = make(_input(work, made))
    assert abs(_onset(audio) - 6000) <= CLOSE_MS
    assert abs(len(audio_content.decode(audio)) / 48 - 19_680) < 60


def test_damaged_first_packets_of_one_channel(work: Path) -> None:
    made = media_samples.filmed(work.parent / "v.mkv", 0.25, damaged=(3, None))
    assert abs(_onset(_split(_input(work, made)), 1000) - 6000) <= CLOSE_MS


# -- where ffmpeg counts from ------------------------------------------------------------------------


@pytest.mark.parametrize("b_frames", [2, 3])
@pytest.mark.parametrize("suffix", ["mkv", "mp4", "ts"])
@pytest.mark.parametrize("late", [2.0, 4.0])
def test_a_clip_is_opened_by_the_files_own_times(work: Path, suffix: str, b_frames: int, late: float) -> None:
    """With three B-frames in Matroska ffmpeg counts ``-ss`` from the start of the audio."""
    made = media_samples.filmed(work.parent / f"v.{suffix}", late, secs=30, flash_secs=20, b_frames=b_frames)
    source = _input(work, made)
    for start_ms, end_ms in ((5500, 29_000), (19_500, 21_000)):
        done = _convert(source, start_ms=start_ms, end_ms=end_ms)
        assert abs(_onset(done.outputs[0].path) + start_ms - 20_000) <= CLOSE_MS
        assert done.outputs[0].info.duration_ms == end_ms - start_ms


def test_a_clip_that_starts_in_a_gap_after_a_late_start(work: Path) -> None:
    talks = media_samples.talks(work.parent / "t.webm", (10, 300), (6, 0), (3, 800))
    source = _input(work, media_samples.film(talks, work.parent / "v.mkv", 2.0, 22))
    done = _convert(source, start_ms=14_000, end_ms=20_000)
    assert abs(_onset(done.outputs[0].path) - 4000) < 25


@pytest.mark.parametrize("early", [0.01, 0.08, 0.5])
def test_a_subtitle_that_starts_first_moves_no_clip(work: Path, early: float) -> None:
    # With the priming of the audio, as ffmpeg 7 writes Matroska, or without.
    whole = _onset(_converted(_input(work, media_samples.filmed(work.parent / "w.mkv", 0.0))))
    assert min(abs(whole - at) for at in (6000, 6021)) <= CLOSE_MS
    source = _input(work, media_samples.with_early_subtitles(work.parent / "s.mkv", early))
    assert abs(_onset(_converted(source)) - whole) <= CLOSE_MS
    for start_ms in (0, 1000, 5500):
        done = _convert(source, start_ms=start_ms, end_ms=7000)
        assert abs(_onset(done.outputs[0].path) + start_ms - whole) <= CLOSE_MS


# -- joined recordings -------------------------------------------------------------------------------


@EVERY
@pytest.mark.parametrize("late", [0.1, 0.5])
@pytest.mark.parametrize("rates", [(44_100, 48_000), (44_100, 48_000, 44_100), (48_000, 48_000, 48_000)])
def test_joined_parts_have_the_silence_once(
    work: Path, rates: tuple[int, ...], late: float, make: Callable[[Path], Path]
) -> None:
    """Every part's clock starts again at the same time. What follows counts on from the audio
    before it."""
    source = _input(work, media_samples.joined(work.parent / "j.ts", late, rates))
    audio = audio_content.decode(make(source))
    for part in range(len(rates)):
        at = 6000 + part * (8000 - late * 1000)
        assert abs(audio_content.onset_ms(audio, round(at) - 2000) - at) < 30 * (part + 1)  # the priming of each
    assert abs(len(audio) / 48 - 8000 - (len(rates) - 1) * (8000 - late * 1000)) < 25 * len(rates) + 25


def test_a_codec_without_sound_in_its_first_packet(work: Path) -> None:
    made = media_samples.filmed(work.parent / "v.mkv", 0.5, codec="wmav2")
    source = _input(work, made)
    info = start.measured(source, media_probe.probe(source, work, POLICY), 0, POLICY)
    assert info.start is not None and 0.49 < info.start.first < 0.55
    assert packets.reading(info, None).first == info.start.first
    assert abs(_onset(_converted(source)) - 6000) <= CLOSE_MS
