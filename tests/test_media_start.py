"""Time 0 of every output is the moment a player shows as 0, also when the audio starts after the
picture (``media.start``). Positions are checked by content: a tone that starts just when the
picture turns white. Real ffmpeg on synthetic recordings; no database."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.core import conversions, edits, timemap
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import packets, start
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import Converted, convert
from specivo_speech.media.edit import Edited, edit
from specivo_speech.media.formats import FILE_DECODE
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import prepare_recognition
from specivo_speech.media.runner import Tool
from tests import audio_content, media_samples

POLICY = MediaPolicy(threads=2)
CONTAINERS = ("mp4", "mov", "mkv", "webm", "ts", "avi")
# How far from the picture a tone may be found: an encoder spreads an onset by a few ms.
CLOSE_MS = 8
# ffmpeg writes the pictures of an AVI one later (40 ms); its MP3 keeps its priming (23 ms), and the
# offset is a number of whole frames (24 ms).
AVI_MS = 44


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory.resolve()


def _input(work: Path, made: Path) -> Path:
    target = work / "input"
    target.write_bytes(made.read_bytes())
    return target


def _filmed(work: Path, suffix: str, late: float, **options: Any) -> Path:
    return _input(work, media_samples.filmed(work.parent / f"v.{suffix}", late, **options))


def _convert(source: Path, **options: Any) -> Converted:
    asked = options if "format" in options else {"preset": "archive", **options}
    return convert(source, source.parent, conversions.parse(asked), POLICY)


def _edit(source: Path, *ranges: tuple[int, int, str], **options: Any) -> Edited:
    operations = [{"start_ms": a, "end_ms": b, "action": action} for a, b, action in ranges]
    return edit(
        source,
        source.parent,
        edits.parse({"operations": operations, "output": {"preset": "archive"}, **options}),
        POLICY,
    )


def _copied(source: Path) -> Path:
    return prepare_recognition(source, source.parent, POLICY).path


def _converted(source: Path) -> Path:
    return _convert(source).outputs[0].path


def _edited(source: Path) -> Path:
    return _edit(source, (100, 200, "silence")).output.path


EVERY = pytest.mark.parametrize("make", [_copied, _converted, _edited])


def _onset(audio: Path, after_ms: int = 0) -> float:
    return audio_content.onset_ms(audio_content.decode(audio), after_ms)


def _length(audio: Path) -> int:
    return round(len(audio_content.decode(audio)) * 1000 / audio_content.RATE)


def _measured(source: Path, stream: int = 0) -> media_probe.Start:
    info = start.measured(source, media_probe.probe(source, source.parent, POLICY), stream, POLICY)
    assert info.start is not None
    return info.start


# -- one timeline, by content ----------------------------------------------------------------------


@pytest.mark.parametrize("late", [0.02, 0.5, 5.0])
@pytest.mark.parametrize("suffix", CONTAINERS)
def test_a_tone_is_where_the_picture_changes(work: Path, suffix: str, late: float) -> None:
    source = _filmed(work, suffix, late)
    flash, close = media_samples.flash_ms(source), AVI_MS if suffix == "avi" else CLOSE_MS
    assert 5900 < flash < 6100
    made = {
        "copy": _onset(_copied(source)),
        "conversion": _onset(_converted(source)),
        "edit": _onset(_edited(source)),
        "clip": _onset(_convert(source, start_ms=5500, end_ms=7000).outputs[0].path) + 5500,
        "clip from the start": _onset(_convert(source, start_ms=0, end_ms=7000).outputs[0].path),
    }
    if _measured(source).offset_ms > 10:  # without silence before it, a packet is not cut at its start
        made["clip from 10 ms"] = _onset(_convert(source, start_ms=10, end_ms=7000).outputs[0].path) + 10
    assert {name: at for name, at in made.items() if abs(at - flash) > close} == {}


@media_samples.FFMPEG_8_0
@pytest.mark.parametrize("suffix", ["mp4", "mkv", "webm", "ts"])
def test_audio_that_starts_first_has_no_silence_before_it(work: Path, suffix: str) -> None:
    """In MPEG-TS it starts with its priming, which a player plays before the picture (and in
    Matroska as ffmpeg 7 writes it)."""
    source = _filmed(work, suffix, -0.5)
    assert _measured(source).offset_ms == 0
    expected = {"ts": [6521], "mkv": [6500, 6521]}.get(suffix, [6500])
    for make in (_copied, _converted, _edited):
        assert min(abs(_onset(make(source)) - at) for at in expected) <= CLOSE_MS


@pytest.mark.parametrize(
    ("suffix", "expected"),
    # 1024 samples of priming: presented in MP4 that only delays its track, and in MPEG-TS. ffmpeg 7
    # writes Matroska so as well, with the 6.5 ms of Opus.
    [("mp4", [479]), ("mov", [500]), ("mkv", [500, 479]), ("webm", [500, 494]), ("ts", [479]), ("avi", [504])],
)
def test_the_offset_is_measured_to_the_millisecond(work: Path, suffix: str, expected: list[int]) -> None:
    offset = _measured(_filmed(work, suffix, 0.5)).offset_ms
    assert min(abs(offset - ms) for ms in expected) <= 1


@media_samples.FFMPEG_8_0
@pytest.mark.parametrize("suffix", CONTAINERS)
def test_a_video_without_an_offset_has_none(work: Path, suffix: str) -> None:
    assert _measured(_filmed(work, suffix, 0.0, secs=2, flash_secs=1)).offset_ms == 0


# -- what else depends on it -----------------------------------------------------------------------


def test_the_length_holds_the_silence_and_the_time_map_is_the_identity(work: Path) -> None:
    source = _filmed(work, "mkv", 5.0)
    done = _convert(source)
    assert abs((done.source.duration_ms or 0) - 8000) < 40 and done.source_duration_known
    ids = timemap.Ids(None, None, None)  # ty: ignore[invalid-argument-type]
    mapped = timemap.for_conversion(
        ids,
        source_duration_ms=done.source.duration_ms,
        output_duration_ms=done.outputs[0].info.duration_ms or 0,
        clip_start_ms=None,
    )
    assert mapped["identity"]
    assert abs((prepare_recognition(source, work, POLICY).source.duration_ms or 0) - 8000) < 40
    assert _edit(source, (0, 100, "silence")).source.duration_ms == done.source.duration_ms


def test_converting_an_output_again_adds_nothing(work: Path) -> None:
    first = _convert(_filmed(work, "mp4", 0.5), preset="playback").outputs[0].path
    once = _onset(first)
    second = _input(work, first)
    again = _convert(second, preset="playback-aac").outputs[0].path
    assert abs(_onset(again) - once) < 8  # ffmpeg 7 keeps the priming of the Opus (6.5 ms)
    assert abs(_onset(_edited(_input(work, again))) - once) < 8


@pytest.mark.parametrize("preset", ["archive", "playback", "playback-aac", "recognition"])
def test_every_preset_holds_it(work: Path, preset: str) -> None:
    source = _filmed(work, "webm", 0.5)
    assert abs(_onset(_convert(source, preset=preset).outputs[0].path) - 6000) < 12


def test_custom_formats_loudness_and_one_output_per_channel_hold_it(work: Path) -> None:
    source = _filmed(work, "mkv", 0.5)
    wav = _convert(source, format={"container": "wav", "codec": "pcm_s16le", "sample_rate": 16000})
    mp3 = _convert(source, format={"container": "mp3", "codec": "mp3"})
    split = _convert(source, channels="split")
    loud = _convert(source, preset="playback", loudness="speech")
    for done in (wav, mp3, split):
        assert abs(_onset(done.outputs[0].path) - 6000) < 12
    raised = audio_content.decode(loud.outputs[0].path)[:, 0]  # the noise as well
    assert audio_content.level(raised, 500, 5890, 5990) < -40 < -30 < audio_content.level(raised, 500, 6010, 6110)
    for done in (wav, mp3, split, loud):
        assert abs((done.outputs[0].info.duration_ms or 0) - 8000) < 80


@pytest.mark.parametrize(("start_ms", "end_ms"), [(500, 3000), (4000, 6500), (4999, 5099)])
def test_a_clip_is_that_part_of_the_whole(work: Path, start_ms: int, end_ms: int) -> None:
    """One that lies in the silence before the audio is silent, as one in a gap is."""
    source = _filmed(work, "mp4", 5.0)
    done = _convert(source, start_ms=start_ms, end_ms=end_ms)
    assert done.outputs[0].info.duration_ms == end_ms - start_ms
    if end_ms < 5000:
        assert not audio_content.decode(done.outputs[0].path).any()
    if end_ms > 6000:
        assert abs(_onset(done.outputs[0].path) + start_ms - 6000) < CLOSE_MS


def test_a_clip_after_the_end_says_so(work: Path) -> None:
    with pytest.raises(MediaRefused) as caught:
        _convert(_filmed(work, "webm", 5.0), start_ms=8100)
    assert caught.value.code == "clip_out_of_range"


def test_ranges_in_the_silence_before_the_audio(work: Path) -> None:
    source = _filmed(work, "mp4", 5.0)
    beeped = _edit(source, (1000, 2000, "beep"))
    audio = audio_content.decode(beeped.output.path)
    assert abs(audio_content.onset_ms(audio, 0) - 1000) < 10 and beeped.windows == 1
    assert abs(audio_content.onset_ms(audio, 2100) - 6000) < CLOSE_MS
    assert beeped.output.info.duration_ms == beeped.source.duration_ms
    cut = _edit(source, (1000, 3000, "cut"))
    assert abs(_onset(cut.output.path) - 4000) < CLOSE_MS
    over = _edit(source, (4000, 5500, "cut"))  # over the start of the audio
    assert abs(_onset(over.output.path) - 4500) < CLOSE_MS


def test_a_range_read_off_the_player_removes_what_is_heard_there(work: Path) -> None:
    """The tone sounds from 6 to 8 seconds of the picture; with half a second less it would show."""
    source = _filmed(work, "mp4", 0.5)
    done = _edit(source, (5990, 8000, "silence"), fade_ms=0)
    assert audio_content.peak(done.output.path, 0, 7950) < -40


# -- the format changes, gaps, clocks ----------------------------------------------------------------


@EVERY
@pytest.mark.parametrize("suffix", ["mkv", "mp4", "ts", "avi"])
def test_a_change_of_the_sample_rate_adds_the_silence_once(
    work: Path, suffix: str, make: Callable[[Path], Path]
) -> None:
    """ffmpeg rebuilds its filter graph there (in MPEG-TS also after the first frame)."""
    changing = media_samples.rate_change(work.parent / "r.mp3")
    made = media_samples.film(changing, work.parent / f"r.{suffix}", 2.0, 8)
    audio = make(_input(work, made))
    assert 2000 < _onset(audio) < 2055  # the priming of MP3, twice in MPEG-TS
    assert abs(_length(audio) - 7050) < 60


@media_samples.FFMPEG_8_0
def test_a_clip_over_a_change_of_the_sample_rate(work: Path) -> None:
    changing = media_samples.rate_change(work.parent / "r.mp3")
    for suffix in ("mkv", "ts"):
        source = _input(work, media_samples.film(changing, work.parent / f"r.{suffix}", 2.0, 8))
        done = _convert(source, start_ms=1000, end_ms=6000)
        assert abs(_onset(done.outputs[0].path) - 1000) < 55
        assert abs((done.outputs[0].info.duration_ms or 0) - 5000) < 60


@EVERY
def test_a_gap_after_a_late_start(work: Path, make: Callable[[Path], Path]) -> None:
    talks = media_samples.talks(work.parent / "t.webm", (3, 300), (4, 0), (3, 800))
    source = _input(work, media_samples.film(talks, work.parent / "v.mkv", 2.0, 14))
    audio = audio_content.decode(make(source))
    assert abs(audio_content.onset_ms(audio, 300) - 2000) < 25
    assert abs(audio_content.onset_ms(audio, 5100) - 9000) < 25
    assert abs(len(audio) / 48 - 12_000) < 60


@pytest.mark.parametrize("suffix", ["webm", "mkv", "ts"])
@pytest.mark.parametrize(("start_ms", "end_ms", "onset"), [(6000, 11_000, 3000), (1000, 8000, 1000), (3000, 11_000, 0)])
def test_clips_of_late_audio_with_a_gap(work: Path, suffix: str, start_ms: int, end_ms: int, onset: int) -> None:
    """From the gap, from before the audio into the gap, and over it."""
    talks = media_samples.talks(work.parent / "t.webm", (3, 300), (4, 0), (3, 800))
    source = _input(work, media_samples.film(talks, work.parent / f"v.{suffix}", 2.0, 14))
    done = _convert(source, start_ms=start_ms, end_ms=end_ms)
    audio = audio_content.decode(done.outputs[0].path)
    assert abs(len(audio) / 48 - (end_ms - start_ms)) < 30
    assert abs(audio_content.onset_ms(audio, 0) - onset) < 55
    if end_ms > 9000:
        gap_ms = max(0, 5300 - start_ms)
        assert abs(audio_content.onset_ms(audio, gap_ms) + start_ms - 9000) < 55


@EVERY
@pytest.mark.parametrize("back", [300, 3000])
def test_a_clock_that_goes_back_after_a_late_start(work: Path, back: int, make: Callable[[Path], Path]) -> None:
    talks = media_samples.talks(work.parent / "t.webm", (6, 300), (6, 800))
    made = media_samples.film(talks, work.parent / "v.webm", 2.0, 14)
    media_samples.restamp(made, lambda at: at - back if at >= 8000 else at, track=2)
    source = _input(work, made)
    assert abs(_length(make(source)) - 14_000) < 60
    assert abs(_onset(make(source), 300) - 2000) < 25


# -- which streams count -----------------------------------------------------------------------------


def test_a_cover_picture_and_subtitles_do_not_count(work: Path) -> None:
    late = media_samples.encoded_tone(work.parent / "a.m4a", "aac", 3)
    source = _input(work, media_samples.with_cover(late, work.parent / "c.m4a"))
    assert media_probe.probe(source, work, POLICY).has_video
    assert _measured(source).offset_ms == 0
    titled = _input(work, media_samples.with_subtitles(late, work.parent / "s.mkv"))
    assert _measured(titled).offset_ms == 0
    for make in (_copied, _converted, _edited):
        assert abs(_length(make(titled)) - 3000) < 80
    clip = _convert(titled, start_ms=0, end_ms=1000).outputs[0].path
    assert _onset(clip) < 70 and _length(clip) == 1000


def test_audio_streams_of_one_file_share_a_clock(work: Path) -> None:
    """The second one starts 2 s after the first: in its output too."""
    source = _input(work, media_samples.two_audio_streams(work.parent / "two.mka", 2.0))
    assert (_measured(source).offset_ms, _measured(source, 1).offset_ms) == (0, 2000)
    done = _convert(source, stream=1)
    assert abs(_onset(done.outputs[0].path) - 2000) < 5


def test_video_packets_come_in_decoding_order(work: Path) -> None:
    """Pictures shown before the first packet's: the lowest time counts."""
    rows = [{"stream_index": 0, "pts_time": str(at), "size": "9", "flags": "___"} for at in (0.2, 0.08, 0.04, 0.12)]
    picture = start._Stream(0, audio=False, rate=0)
    for row in rows:
        picture.add(row)
    assert picture.first == 0.04 and not picture.settled


def test_a_stream_that_starts_after_the_first_packets(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _filmed(work, "mkv", 5.0)
    monkeypatch.setattr(start, "_HEAD", 20)
    found = _measured(source)
    assert found.offset_ms in (5000, 4979) and round(found.zero, 3) == 0.0  # 4979: as ffmpeg 7 writes it


@pytest.mark.parametrize("make", [_copied, _converted, _edited])
def test_packets_without_times_are_refused(
    work: Path, make: Callable[[Path], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The offset cannot be measured: no output at a wrong time."""
    source = _filmed(work, "mkv", 0.5)
    listed = start.show

    def without_times(*args: Any) -> bytes:
        data = json.loads(listed(*args))
        for row in data["packets"]:
            if row["stream_index"] == 0:
                row |= {"pts_time": "N/A", "dts_time": "N/A"}
        return json.dumps(data).encode()

    monkeypatch.setattr(start, "show", without_times)
    with pytest.raises(MediaRefused) as caught:
        make(source)
    assert caught.value.code == "media_check_failed"
    assert [p.name for p in work.iterdir()] == ["input"]


def test_a_transcription_without_the_packet_list_still_knows_the_offset(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _filmed(work, "webm", 0.5)
    monkeypatch.setattr(packets, "_LIST_BYTES", 100)
    assert abs(_onset(_copied(source)) - 6000) < 10


def test_transport_streams_whose_clock_is_about_to_wrap(work: Path) -> None:
    """Their timestamps start anywhere; the counter starts again after 26.5 hours."""
    made = media_samples.filmed(work.parent / "v.ts", 5.0)
    for offset in ("20000", "95440"):
        moved = media_samples.recode(made, work.parent / "w.ts", "copy", "-c:v", "copy", "-output_ts_offset", offset)
        source = _input(work, moved)
        assert abs(_onset(_copied(source)) - 6000) < CLOSE_MS
        clip = _convert(source, start_ms=5500, end_ms=7000).outputs[0].path
        assert abs(_onset(clip) - 500) < CLOSE_MS


# -- bounds ------------------------------------------------------------------------------------------


@EVERY
def test_an_absurd_offset_is_refused(work: Path, make: Callable[[Path], Path]) -> None:
    """A few kilobytes whose audio starts after hours buy no hours of silence."""
    tone = media_samples.encoded_tone(work.parent / "t.mka", "aac", 2)
    source = _input(work, media_samples.film(tone, work.parent / "far.mkv", 5 * 3600.0, 1))
    with pytest.raises(MediaRefused) as caught:
        make(source)
    assert caught.value.code in ("media_check_failed", "media_limit_exceeded")
    assert [p.name for p in work.iterdir()] == ["input"]


def test_silence_that_does_not_fit_in_the_tools_memory_is_refused(work: Path) -> None:
    tone = media_samples.encoded_tone(work.parent / "t.mka", "flac", 2, "-ar", "96000", "-ac", "8")
    source = _input(work, media_samples.film(tone, work.parent / "far.mkv", 1200.0, 1))
    source.write_bytes(source.read_bytes() + bytes(4_000_000))  # large enough to be believed
    with pytest.raises(MediaRefused) as caught:
        _convert(source)
    assert caught.value.code == "media_limit_exceeded"


@media_samples.FFMPEG_8_0
def test_audio_without_damage_is_not_taken_for_damaged(work: Path) -> None:
    """ffmpeg says something of the picture, whose decoder is not allowed, in any video."""
    for suffix in CONTAINERS:
        source = _filmed(work, suffix, 0.5)
        file = start.SourceFile(source, media_probe.probe(source, work, POLICY), None)
        frames, damaged = file.first_frames(0, POLICY.probe_limits())
        assert len(frames) > 50 and not damaged
        assert [frame.graph for frame in frames].count(True) == 1 and start._behind(frames)[0] == 0.0


@media_samples.FFMPEG_8_0
def test_no_offset_leaves_the_command_as_it_is(work: Path) -> None:
    source = _filmed(work, "webm", 0.0, secs=2, flash_secs=1)
    info = start.measured(source, media_probe.probe(source, work, POLICY), 0, POLICY)
    reading = packets.reading(info, packets.read(source, info, 0, POLICY))
    assert (reading.zero, reading.first, reading.packet_filter(), reading.options()) == (None, None, (), ())


@pytest.mark.parametrize("late", [0.0, 0.5])
def test_only_the_first_frames_of_the_audio_are_decoded(work: Path, late: float) -> None:
    """The measurement reads packets under the probe's own lists, and decodes no picture."""
    source = _filmed(work, "mp4", late)
    seen: list[tuple[Any, ...]] = []
    original = media_probe.run_media_tool

    def spy(call: Any, *args: Any) -> Any:
        seen.append((call.program, call.guard, "-nofind_stream_info" in call.args, "-vn" in call.args))
        return original(call, *args)

    info = media_probe.probe(source, work, POLICY)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(media_probe, "run_media_tool", spy)
        patch.setattr(start, "run_media_tool", spy)
        start.measured(source, info, 0, POLICY)
    packets_only = (Tool.FFPROBE, media_probe.FILE_STREAMS, True, False)
    assert seen == [packets_only, (Tool.FFMPEG, FILE_DECODE, False, True)]
