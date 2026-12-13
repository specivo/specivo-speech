"""One timeline for a transcript, a conversion and an edit: clocks that jitter, go back or jump,
and clips of such files. What is heard is checked by frequency, not only by length. Real ffmpeg on
synthetic audio; no database."""

from __future__ import annotations

import random
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from specivo_speech.core import conversions, edits
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import packets
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import Converted, convert
from specivo_speech.media.edit import edit
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import prepare_recognition
from tests import media_samples

POLICY = MediaPolicy(threads=2)
TONES = ((6, 300), (6, 800), (6, 1200), (6, 2300))
SPOKEN = [(6, 300), (6, 800), (6, 1200), (6, 2300)]


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory.resolve()


def _talks(work: Path, *parts: tuple[float, int], fmt: str = "webm", live: bool = False) -> Path:
    made = media_samples.talks(work.parent / f"made.{fmt}", *(parts or TONES))
    if live:
        made = media_samples.unstated_length(made, work.parent / "live.webm")
    return _input(work, made)


def _input(work: Path, made: Path) -> Path:
    target = work / "input"
    target.write_bytes(made.read_bytes())
    return target


def _heard(audio: Path) -> list[tuple[int, int]]:
    """The audio as (seconds, hertz) runs; 0 hertz is silence. Parts of up to 0.6 seconds are
    left out: an edge between two tones, the gap before the first late packet."""
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(audio), "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
        capture_output=True,
        check=True,
    ).stdout
    samples = np.frombuffer(pcm, dtype="<i2")
    runs: list[list[int]] = []
    for at in range(0, len(samples) - 799, 800):  # tenths of a second
        window = samples[at : at + 800]
        loud = np.abs(window.astype(int)).max() > 300
        hertz = int(round(float(np.abs(np.fft.rfft(window)).argmax()) / 10) * 100) if loud else 0
        if runs and runs[-1][1] == hertz:
            runs[-1][0] += 1
        else:
            runs.append([1, hertz])
    long: list[list[int]] = []
    for tenths, hertz in runs:
        if tenths > 6 and long and long[-1][1] == hertz:
            long[-1][0] += tenths
        elif tenths > 6:
            long.append([tenths, hertz])
    return [(round(tenths / 10), hertz) for tenths, hertz in long]


def _convert(source: Path, **options: Any) -> Converted:
    return convert(source, source.parent, conversions.parse({"preset": "archive", **options}), POLICY)


def _copied(source: Path) -> Path:
    return prepare_recognition(source, source.parent, POLICY).path


def _converted(source: Path) -> Path:
    return _convert(source).outputs[0].path


def _edited(source: Path) -> Path:
    """Only the first 200 ms are changed."""
    ask = {"operations": [{"start_ms": 0, "end_ms": 200, "action": "silence"}], "output": {"preset": "archive"}}
    return edit(source, source.parent, edits.parse(ask), POLICY).output.path


EVERY = pytest.mark.parametrize("make", [_copied, _converted, _edited])


def _burst(ms: int) -> Callable[[int], int]:
    """Stamped when they arrive: all packets of ``ms`` at once."""
    return lambda at: at // ms * ms if at > 0 else at


def _stall(at: int) -> int:
    """Every two seconds nothing arrives for 300 ms, then all of it."""
    return max(at, at // 2000 * 2000 + 300) if at >= 2000 else at


# -- clocks -------------------------------------------------------------------------------------


@EVERY
@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("clock", [_burst(200), _burst(500), _stall], ids=["200", "500", "stall"])
def test_jitter_adds_nothing_that_lasts(
    work: Path, clock: Callable[[int], int], live: bool, make: Callable[[Path], Path]
) -> None:
    source = media_samples.restamp(_talks(work, live=live), clock)
    made = make(source)
    assert _heard(made) == SPOKEN
    assert abs((media_probe.probe(made, work, POLICY).duration_ms or 0) - 24_000) < 550


@EVERY
@pytest.mark.parametrize("back", [300, 900, 1100, 5000])
def test_a_clock_set_back_loses_nothing(work: Path, back: int, make: Callable[[Path], Path]) -> None:
    """From a second on it is a new start, and a later gap keeps its length; below, the gap is
    shorter by the step."""
    source = _talks(work, (10, 300), (5, 800), (6, 0), (5, 1200), live=True)
    media_samples.restamp(source, lambda at: at - back if at >= 10_000 else at)
    gap = round(6 - back / 1000) if back < 1000 else 6
    assert _heard(make(source)) == [(10, 300), (5, 800), (gap, 0), (5, 1200)]


@EVERY
@pytest.mark.parametrize("states", [22, 30])
def test_one_whose_header_states_a_length(work: Path, states: int, make: Callable[[Path], Path]) -> None:
    """The highest timestamp, or all that the file holds."""
    source = media_samples.clock_set_back(_talks(work, (10, 300), (10, 800), (10, 1200)), 10, 8)
    source = _input(work, media_samples.claim(source, states))
    assert _heard(make(source)) == [(10, 300), (10, 800), (10, 1200)]
    assert abs((prepare_recognition(source, work, POLICY).source.duration_ms or 0) - 30_000) < 50


@EVERY
@pytest.mark.parametrize("every", [3000, 3200], ids=["ends-ahead", "ends-set-back"])
@pytest.mark.parametrize("back", [300, 900, 1100, 5000])
def test_a_clock_that_goes_to_and_fro_adds_nothing(
    work: Path, back: int, every: int, make: Callable[[Path], Path]
) -> None:
    source = media_samples.restamp(_talks(work), lambda at: at - back if at // every % 2 else at)
    assert _heard(make(source)) == SPOKEN


def test_small_steps_back_add_up_to_a_new_start() -> None:
    def clock(times: int) -> packets.Timeline:
        steps = [(at - 0.4 * min(times, at // 5) + (6 if at >= 20 else 0), 0.1) for at in np.arange(0, 300) / 10]
        follower = packets.Follower()
        for at, secs in steps:
            follower.add(float(at), secs)
        found = follower.timeline()
        assert found is not None
        return found

    assert [clock(times).restarts for times in (0, 1, 2, 3)] == [0, 0, 0, 1]
    assert [round(clock(times).length_ms / 1000, 1) for times in (0, 1, 2, 3)] == [36.0, 35.6, 35.2, 36.0]


@pytest.mark.parametrize("seed", range(12))
def test_the_packets_tell_what_the_filter_writes(work: Path, seed: int) -> None:
    """Any mix of steps back, gaps and jitter: the same length, and every sample is kept."""
    dice = random.Random(seed)
    moves, moved = [], 0
    for at in sorted(dice.sample(range(1000, 29_000, 500), 6)):
        step = dice.choice([-dice.randint(1000, 8000), dice.randint(200, 6000), -dice.randint(120, 990)])
        if abs(moved + step) < 25_000:
            moved += step
            moves.append((at, moved))
    source = _talks(work, (30, 600))
    media_samples.restamp(source, lambda at: max(-20, at + next((by for since, by in moves[::-1] if at >= since), 0)))
    info = media_probe.probe(source, work, POLICY)
    found = packets.read(source, info, 0, POLICY)
    assert found is not None
    made = work / "made.wav"
    reading = packets.reading(info, found)
    subprocess.run(["ffmpeg", "-v", "error", "-i", source, "-af", reading.filters(200_000), made], check=True)
    assert abs((media_probe.probe(made, work, POLICY).duration_ms or 0) - found.length_ms) < 60
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", made, "-f", "s16le", "-"], capture_output=True).stdout
    tenths = np.abs(np.frombuffer(pcm, dtype="<i2").astype(int)[: len(pcm) // 2 // 480 * 480]).reshape(-1, 480)
    assert (tenths.max(axis=1) > 300).sum() >= 2980


def test_without_the_packets_silence_that_the_header_does_not_know_is_left_out(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last guard: the filled copy is longer than the stated length, the dense one fits."""
    source = media_samples.restamp(_talks(work), lambda at: at - 2000 if at // 3000 % 2 else at)
    monkeypatch.setattr(packets, "read", lambda *a: None)
    prepared = prepare_recognition(source, work, POLICY)
    assert _heard(prepared.path) == SPOKEN
    assert [p.name for p in work.iterdir() if p.is_file()] == ["input"]


def test_growth_that_nothing_explains_is_refused(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither copy has the stated length."""
    source = _input(work, media_samples.claim(_talks(work, (5, 300), (10, 0), (5, 800)), 13))
    known = packets.Timeline(0.0, 13.0, 13.0, 13.0)
    monkeypatch.setattr(packets, "read", lambda *a: known)
    with pytest.raises(MediaRefused) as caught:
        prepare_recognition(source, work, POLICY)
    assert caught.value.code == "media_check_failed"
    assert [p.name for p in work.iterdir()] == ["input"]


# -- joined MPEG-TS -----------------------------------------------------------------------------


def _ts(target: Path, rate: int, hertz: int, offset: float = 0) -> bytes:
    options = ("-ar", str(rate), "-output_ts_offset", str(offset))
    media_samples.encoded_tone(target, "aac", 5, *options, hertz=hertz)
    return target.read_bytes()


@EVERY
def test_joined_transport_streams_of_two_sample_rates(work: Path, make: Callable[[Path], Path]) -> None:
    source = work / "input"
    source.write_bytes(_ts(work.parent / "a.ts", 48_000, 300) + _ts(work.parent / "b.ts", 24_000, 800))
    made = make(source)
    assert _heard(made) == [(5, 300), (5, 800)]
    assert abs((media_probe.probe(made, work, POLICY).duration_ms or 0) - 10_100) < 100
    # A container with timestamps of its own: those of the second part follow the first's.
    m4a = _convert(source, preset="playback-aac").outputs[0]
    assert _heard(m4a.path) == [(5, 300), (5, 800)] and abs((m4a.info.duration_ms or 0) - 10_100) < 100


@pytest.mark.parametrize("make", [_converted, _edited])
def test_a_gap_where_the_sample_rate_changes_is_not_lost_in_silence(
    work: Path, make: Callable[[Path], Path], caplog: pytest.LogCaptureFixture
) -> None:
    """ffmpeg starts its filters again there and does not see the gap. A transcription goes on:
    its words are all there."""
    source = work / "input"
    source.write_bytes(_ts(work.parent / "a.ts", 48_000, 300) + _ts(work.parent / "b.ts", 24_000, 800, offset=11))
    with pytest.raises(MediaRefused) as caught:
        make(source)
    assert caught.value.code == "media_check_failed" and "a gap is missing" in caught.value.detail
    assert _heard(_convert(source, start_ms=11_500, end_ms=14_500).outputs[0].path) == [(3, 800)]
    caplog.clear()
    assert _heard(_copied(source)) == [(5, 300), (5, 800)]
    assert [r.getMessage()[:38] for r in caplog.records if r.levelname == "WARNING"] == [
        "The recognition audio lacks a gap of 5"
    ]


@pytest.mark.parametrize(("start", "end", "heard"), [(2, 8, [(3, 300), (3, 800)]), (7, None, [(3, 800), (5, 1200)])])
@pytest.mark.parametrize("preset", ["archive", "playback"])
def test_a_clip_of_joined_parts_of_different_formats(
    work: Path, preset: str, start: int, end: int | None, heard: list[tuple[int, int]]
) -> None:
    """ffmpeg starts its filters again at each change: start and length apply to the whole once."""
    parts = [
        media_samples.encoded_tone(work.parent / f"{hertz}.ts", "ac3", 5, "-ac", str(channels), hertz=hertz)
        for channels, hertz in ((6, 300), (2, 800), (6, 1200))
    ]
    source = work / "input"
    source.write_bytes(b"".join(part.read_bytes() for part in parts))
    done = _convert(source, preset=preset, start_ms=start * 1000, end_ms=end * 1000 if end else None)
    assert _heard(done.outputs[0].path) == heard
    assert abs((done.outputs[0].info.duration_ms or 0) - ((end or 15) - start) * 1000) < 150
    assert sorted(p.name for p in work.iterdir() if p.is_file()) == ["input"]


def test_a_clip_that_lacks_a_part_is_refused(work: Path) -> None:
    """The gap at the change of format is in the clip, and ffmpeg does not see it."""
    source = work / "input"
    source.write_bytes(_ts(work.parent / "a.ts", 48_000, 300) + _ts(work.parent / "b.ts", 24_000, 800, offset=11))
    with pytest.raises(MediaRefused) as caught:
        _convert(source, start_ms=2000, end_ms=8000)
    assert caught.value.code == "media_check_failed"


# -- lengths of packets ----------------------------------------------------------------------------


@EVERY
@pytest.mark.parametrize("kept", [((3, 9), (14, 20)), ((14, 20), (3, 9))])
def test_an_edit_list_that_leaves_a_piece_out(
    work: Path, kept: tuple[tuple[float, float], ...], make: Callable[[Path], Path]
) -> None:
    made = media_samples.recode(_talks(work), work.parent / "cut.m4a", "aac")
    source = _input(work, media_samples.edit_list(made, *kept))
    heard: dict[tuple[float, float], list[tuple[int, int]]] = {
        (3, 9): [(3, 300), (3, 800)],
        (14, 20): [(4, 1200), (2, 2300)],
    }
    assert _heard(make(source)) == [run for part in kept for run in heard[part]]
    done = _convert(source, start_ms=1000, end_ms=8000)
    assert abs((done.outputs[0].info.duration_ms or 0) - 7000) < 50


@EVERY
def test_a_trimmed_recording_with_gaps(work: Path, make: Callable[[Path], Path]) -> None:
    made = media_samples.recode(_talks(work, (6, 300), (8, 0), (6, 800)), work.parent / "gaps.mka", "aac")
    made = media_samples.recode(made, work.parent / "gaps.m4a", "copy")
    source = _input(work, media_samples.edit_list(made, (3, 20)))
    assert _heard(make(source)) == [(3, 300), (8, 0), (6, 800)]


@EVERY
@pytest.mark.parametrize(
    ("codec", "options"),
    [
        ("aac", ("-ar", "48000")),
        ("aac", ("-ar", "44100")),
        ("libmp3lame", ("-ar", "44100")),
        ("libopus", ("-frame_duration", "2.5")),
    ],
)
def test_rounded_lengths_of_packets_do_not_add_up(
    work: Path, codec: str, options: tuple[str, ...], make: Callable[[Path], Path]
) -> None:
    """Matroska states 21 ms for 21.33: the samples would not fill the timestamps' range."""
    source = _input(work, media_samples.recode(_talks(work), work.parent / "r.mka", codec, *options))
    media_samples.restamp(source, lambda at: at - 1500 if at // 3000 % 2 else at)
    assert _heard(make(source)) == SPOKEN


def test_a_packet_list_row_by_row() -> None:
    """Cut anywhere; discarded packets, packets without a timestamp, or without a length."""
    rows = b"-0.02,0.02,KD_\n0.000,0.021,K__\n0.0213,0.021,K__,\nN/A,0.021,K__\n0.064,N/A,K__\n0.0853,N/A,K__\n"
    for cut in range(1, 12):
        follower = packets.Follower()
        listed = packets.PacketList(0.0, follower)
        for at in range(0, len(rows), cut):
            listed.feed(rows[at : at + cut])
        listed.close()
        found = follower.timeline()
        assert found is not None and (found.start, found.gaps) == (0, ())
        assert found.end == pytest.approx(0.1066, abs=0.0003)


@EVERY
@pytest.mark.parametrize("codec", ["libmp3lame", "ac3", "pcm_alaw"])
def test_a_live_recording_whose_length_is_a_guess(work: Path, codec: str, make: Callable[[Path], Path]) -> None:
    """ffprobe takes it from the bit rate, and says nothing of it."""
    live = ("-ar", "8000", "-live", "1") if codec == "pcm_alaw" else ("-live", "1")
    source = _input(work, media_samples.recode(_talks(work), work.parent / "live.mkv", codec, *live))
    assert media_probe.probe(source, work, POLICY).duration_estimated
    assert _heard(make(source)) == SPOKEN


def test_a_clock_that_goes_to_and_fro_and_a_gap(work: Path) -> None:
    """Which jump is the gap is not known: words in order for a transcription, else refused."""
    source = _talks(work, (6, 300), (6, 800), (5, 0), (6, 1200), (6, 2300))
    media_samples.restamp(source, lambda at: at - 1500 if at // 2000 % 2 else at)
    assert _heard(_copied(source)) == SPOKEN
    for ask in (_converted, _edited, lambda it: _convert(it, start_ms=2000, end_ms=8000)):
        with pytest.raises(MediaRefused) as caught:
            ask(source)
        assert caught.value.code == "media_check_failed"


# -- clips --------------------------------------------------------------------------------------

GAPS = ((5, 300), (30, 0), (5, 800), (15, 0), (5, 1200))


@pytest.mark.parametrize("preset", ["archive", "playback"])
@pytest.mark.parametrize("source", ["webm", "ogg", "live"])
@pytest.mark.parametrize(
    ("start", "end", "heard"),
    [
        (20_000, 60_000, [(15, 0), (5, 800), (15, 0), (5, 1200)]),
        (10_000, 30_000, [(20, 0)]),
        (2_000, 12_000, [(3, 300), (7, 0)]),
        (36_000, 38_000, [(2, 800)]),
        (5_200, None, [(30, 0), (5, 800), (15, 0), (5, 1200)]),
    ],
)
def test_a_clip_keeps_the_silence_at_its_ends(
    work: Path, source: str, preset: str, start: int, end: int | None, heard: list[tuple[int, int]]
) -> None:
    fmt = "ogg" if source == "ogg" else "webm"
    made = _talks(work, *GAPS, fmt=fmt, live=source == "live")
    done = _convert(made, preset=preset, start_ms=start, end_ms=end)
    found = [run for run in _heard(done.outputs[0].path) if run[0] > (source == "ogg")]
    assert [hertz for _, hertz in found] == [hertz for _, hertz in heard]
    # Ogg times a page, not a packet: the last second of a tone may be found after the gap.
    assert all(abs(a - b) <= (source == "ogg") for (a, _), (b, _) in zip(found, heard, strict=True))
    assert abs((done.outputs[0].info.duration_ms or 0) - ((end or 60_000) - start)) < 30


def test_a_clip_after_the_end_says_so(work: Path) -> None:
    with pytest.raises(MediaRefused) as caught:
        _convert(_talks(work, *GAPS, live=True), start_ms=61_000)
    assert caught.value.code == "clip_out_of_range"


def test_a_clip_of_an_hour_long_gap_needs_no_more_silence_than_it_holds(work: Path) -> None:
    """Opened before the gap, whose start is then moved up to the clip."""
    source = _input(work, media_samples.jump(work.parent / "jump.webm", gap_secs=3600))
    info = media_probe.probe(source, work, POLICY)
    reading = packets.reading(info, packets.read(source, info, 0, POLICY), 3_000_000, 3_010_000)
    assert 0 <= reading.seek_ms < 1000 and reading.hold_ms == 2_999_000


def test_a_clip_is_opened_at_its_start(work: Path) -> None:
    """Nothing before it is decoded, unless the file's timestamps are not the output's times."""
    source = _talks(work)
    info = media_probe.probe(source, work, POLICY)
    plain = packets.reading(info, packets.read(source, info, 0, POLICY), 20_000, 21_000)
    assert (plain.seek_ms, plain.hold_ms) == (20_000, None)
    media_samples.restamp(source, lambda at: at - 3000 if at >= 10_000 else at)
    back = packets.reading(info, packets.read(source, info, 0, POLICY), 20_000, 21_000)
    assert (back.seek_ms, back.start_ms, back.end_ms) == (0, 20_000, 21_000)


def test_a_clip_after_the_clock_went_back_is_the_same_part_of_the_whole(work: Path) -> None:
    source = media_samples.restamp(_talks(work, live=True), lambda at: at - 5000 if at >= 9000 else at)
    assert _heard(_converted(source)) == SPOKEN
    for start, hertz in ((1000, 300), (7000, 800), (13_000, 1200), (20_000, 2300)):
        done = _convert(source, start_ms=start, end_ms=start + 3000)
        assert _heard(done.outputs[0].path) == [(3, hertz)]


def test_loudness_keeps_a_clips_length(work: Path) -> None:
    done = _convert(_talks(work, *GAPS), preset="playback", start_ms=20_000, end_ms=60_000, loudness="speech")
    assert _heard(done.outputs[0].path) == [(15, 0), (5, 800), (15, 0), (5, 1200)]
    assert abs((done.outputs[0].info.duration_ms or 0) - 40_000) < 30


# -- audio that starts late ------------------------------------------------------------------------


@EVERY
@pytest.mark.parametrize(("late", "secs"), [(7, 5), (5, 30)])
@pytest.mark.parametrize(("fmt", "codec"), [("webm", "libopus"), ("mkv", "flac"), ("ogg", "libopus")])
def test_a_recording_whose_first_timestamp_is_late(
    work: Path, fmt: str, codec: str, late: int, secs: int, make: Callable[[Path], Path]
) -> None:
    """Only audio: its length is what it holds, and everything counts from its first sample."""
    made = media_samples.encoded_tone(work.parent / f"l.{fmt}", codec, secs, "-output_ts_offset", str(late))
    source = _input(work, made)
    assert abs((prepare_recognition(source, work, POLICY).source.duration_ms or 0) - secs * 1000) < 50
    assert abs((media_probe.probe(make(source), work, POLICY).duration_ms or 0) - secs * 1000) < 50


@EVERY
@pytest.mark.parametrize("late", [5, 30])
def test_one_whose_header_states_the_length_and_not_the_end(
    work: Path, late: int, make: Callable[[Path], Path]
) -> None:
    made = media_samples.recode(_talks(work), work.parent / "l.webm", "copy", "-output_ts_offset", str(late))
    source = _input(work, media_samples.claim(made, 24))
    assert _heard(make(source)) == SPOKEN
    assert abs((prepare_recognition(source, work, POLICY).source.duration_ms or 0) - 24_000) < 50
    assert _heard(_convert(source, start_ms=19_000, end_ms=24_000).outputs[0].path) == [(5, 2300)]


@pytest.mark.parametrize("suffix", ["mkv", "ts"])
def test_a_clip_of_a_video_whose_audio_starts_later(work: Path, suffix: str) -> None:
    """A clip counts from the start of the file, not from its first sample."""
    made = media_samples.with_picture(_talks(work), work.parent / f"v.{suffix}", 4, 28)
    source = _input(work, made)
    for start, end, heard in ((2, 8, [(4, 300)]), (11, 18, [(5, 800), (2, 1200)])):
        done = _convert(source, start_ms=start * 1000, end_ms=end * 1000)
        assert _heard(done.outputs[0].path) == heard


def test_a_clip_in_a_gap_of_a_video_whose_audio_starts_later_is_refused(work: Path) -> None:
    talks = _talks(work, (5, 300), (10, 0), (5, 800))
    source = _input(work, media_samples.with_picture(talks, work.parent / "v.mkv", 4, 24))
    with pytest.raises(MediaRefused) as caught:
        _convert(source, start_ms=12_000, end_ms=22_000)
    assert caught.value.code == "media_check_failed"


# -- a list of packets past its limits -----------------------------------------------------------


def test_without_the_list_of_packets_only_a_transcription_goes_on(
    work: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = _talks(work, *GAPS)
    monkeypatch.setattr(packets, "_LIST_BYTES", 1000)
    for ask in (_converted, _edited, lambda it: _convert(it, start_ms=20_000, end_ms=60_000)):
        with pytest.raises(MediaRefused) as caught:
            ask(source)
        assert caught.value.code == "media_limit_exceeded"
    assert _heard(_copied(source)) == list(GAPS)
    assert any("without the packets' timeline" in record.getMessage() for record in caplog.records)


def test_a_recording_with_more_gaps_than_are_kept(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its clips are read from the beginning, and have the same silence."""
    monkeypatch.setattr(packets, "MOST_GAPS", 1)
    source = _talks(work, *GAPS)
    info = media_probe.probe(source, work, POLICY)
    found = packets.read(source, info, 0, POLICY)
    assert found is not None and (len(found.gaps), found.every_gap) == (1, False)
    assert abs(found.length_ms - 60_000) < 50
    assert packets.reading(info, found, 45_000, 60_000).seek_ms == 0
    assert _heard(_convert(source, start_ms=45_000, end_ms=60_000).outputs[0].path) == [(10, 0), (5, 1200)]
