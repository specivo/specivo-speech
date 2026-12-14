"""Voice messages of very low bit rate: accepted whole, while a small file that claims hours
still gets no more than its size allows. Real ffmpeg on synthetic audio; no database."""

from __future__ import annotations

import resource
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from specivo_speech.core import conversions, edits
from specivo_speech.core.errors import MEDIA_REFUSALS, MediaRefused
from specivo_speech.media import convert as media_convert
from specivo_speech.media import edit as media_edit
from specivo_speech.media import policy as media_policy
from specivo_speech.media import presets
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import convert
from specivo_speech.media.edit import edit
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import prepare_recognition
from specivo_speech.media.probe import AudioStream, MediaInfo
from specivo_speech.media.timeline import Reading, converted
from tests import media_samples

POLICY = MediaPolicy(threads=2)
CUT = {"operations": [{"start_ms": 1000, "end_ms": 2000, "action": "cut"}]}


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory.resolve()


def _input(work: Path, made: Path) -> Path:
    target = work / "input"
    target.write_bytes(made.read_bytes())
    return target


def _kbps(made: Path, secs: float) -> float:
    return made.stat().st_size * 8 / secs / 1000


def _converted_ms(source: Path, preset: str = "playback", policy: MediaPolicy = POLICY, **options: Any) -> int:
    done = convert(source, source.parent, conversions.parse({"preset": preset, **options}), policy)
    return done.outputs[0].info.duration_ms or 0


def _edited_ms(source: Path, policy: MediaPolicy = POLICY) -> int:
    return edit(source, source.parent, edits.parse(CUT), policy).output.info.duration_ms or 0


@pytest.mark.parametrize("kbps", [6, 8, 12])
@pytest.mark.parametrize("container", ["ogg", "webm"])
def test_an_opus_voice_message_is_converted_whole(work: Path, kbps: int, container: str) -> None:
    made = media_samples.voice(work.parent / f"v.{container}", kbps=kbps)
    assert _kbps(made, 20) < 16
    assert abs(_converted_ms(_input(work, made)) - 20_000) < 300


def test_every_kind_of_job_takes_one(work: Path) -> None:
    source = _input(work, media_samples.voice(work.parent / "v.ogg", kbps=8))
    for preset in ("playback-aac", "recognition", "archive"):
        assert abs(_converted_ms(source, preset) - 20_000) < 300
    assert abs(_edited_ms(source) - 19_000) < 300
    assert abs((prepare_recognition(source, work, POLICY).output.duration_ms or 0) - 20_000) < 300


@pytest.mark.parametrize("container", ["ogg", "webm"])
def test_one_with_long_silence_left_out_by_the_sender(work: Path, container: str) -> None:
    """20 seconds of voice, then 20 minutes in which only every twentieth packet was sent."""
    full = media_samples.voice(work.parent / f"full.{container}", silence_secs=1200)
    made = media_samples.discontinuous(full, work.parent / f"dtx.{container}", talk_secs=20)
    assert _kbps(made, 1220) < 0.6
    source = _input(work, made)
    # Ogg times a page, not a packet: what was left out of the last one is not known.
    assert abs(_converted_ms(source) - 1_220_000) < 2000
    assert abs(_converted_ms(source, "recognition") - 1_220_000) < 2000


def test_one_whose_header_states_no_length(work: Path) -> None:
    """As a browser records: the size alone bounds it, also when most of it is silence."""
    made = media_samples.voice(work.parent / "v.webm", silence_secs=60)
    source = _input(work, media_samples.unstated_length(made, work.parent / "live.webm"))
    assert media_probe.probe(source, work, POLICY).duration_ms is None
    assert abs(_converted_ms(source) - 80_000) < 300
    assert abs(_edited_ms(source) - 79_000) < 300


@pytest.mark.parametrize("wide", [False, True], ids=["nb", "wb"])
def test_amr_at_its_lowest_rate(work: Path, wide: bool) -> None:
    source = _input(work, media_samples.amr(work.parent / "v.amr", secs=40, wide=wide))
    assert media_probe.probe(source, work, POLICY).duration_estimated
    assert abs(_converted_ms(source) - 40_000) < 300
    assert abs(_edited_ms(source) - 39_000) < 300


@pytest.mark.parametrize("silence", [10, 30, 60, 120, 300])
@pytest.mark.parametrize("container", ["ogg", "webm"])
def test_a_short_message_that_ends_in_silence(work: Path, container: str, silence: int) -> None:
    """An Ogg page has one time for all its packets: what was left out of the last one, about
    a second, is not known. It is more than the tolerance of a short message."""
    full = media_samples.voice(work.parent / f"full.{container}", silence_secs=silence)
    source = _input(work, media_samples.discontinuous(full, work.parent / f"dtx.{container}", talk_secs=20))
    stated = (20 + silence) * 1000
    copied = prepare_recognition(source, work, POLICY).output.duration_ms or 0
    for made in (_converted_ms(source), _edited_ms(source) + 1000, copied):
        assert stated - 1600 < made < stated + 300


def test_loudness_keeps_the_silence_that_was_left_out(work: Path) -> None:
    source = _input(work, media_samples.talks(work.parent / "t.webm", (5, 300), (20, 0), (5, 1200)))
    done = convert(source, work, conversions.parse({"preset": "playback", "loudness": "speech"}), POLICY)
    assert abs((done.outputs[0].info.duration_ms or 0) - 30_000) < 400
    assert [round(_heard(done.outputs[0].path, at), -2) for at in (2000, 15_000, 27_000)] == [300, 0, 1200]


def test_an_ogg_that_lacks_more_than_a_page_still_fails(work: Path) -> None:
    info = MediaInfo("ogg", 60_000, 1, (_stream("opus"),), False)
    expect = media_convert.Expectation.of(info, 3600).within(info, 0, POLICY, 10**6)
    media_convert.check_whole(58_100, expect)
    with pytest.raises(MediaRefused):
        media_convert.check_whole(57_900, expect)
    vorbis = MediaInfo("ogg", 60_000, 1, (_stream("vorbis"),), False)
    with pytest.raises(MediaRefused):
        media_convert.check_whole(58_100, media_convert.Expectation.of(vorbis, 3600).within(vorbis, 0, POLICY, 10**6))


# -- gaps: every output has the recording's own times -----------------------------------------

# 5 s at 300 Hz, a gap of 70 s (longer than ffmpeg believes of an Ogg), 5 s at 1200 Hz.
GAPPED = ((5, 300), (70, 0), (5, 1200))


def _heard(path: Path, at_ms: int) -> int:
    """The loudest frequency of half a second of ``path``; 0 for silence."""
    command = ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "8000", "-f", "s16le", "-"]
    pcm = np.frombuffer(subprocess.run(command, check=True, capture_output=True).stdout, dtype="<i2")
    samples = pcm[at_ms * 8 :][:4000]
    if len(samples) == 0 or np.abs(samples).max() < 300:
        return 0
    return int(np.abs(np.fft.rfft(samples)).argmax() * 8000 / len(samples))


@pytest.fixture(params=["ogg", "webm", "unstated"])
def gapped(request: pytest.FixtureRequest, work: Path) -> Path:
    kind = request.param
    made = media_samples.talks(work.parent / f"talk.{'ogg' if kind == 'ogg' else 'webm'}", *GAPPED)
    return _input(work, media_samples.unstated_length(made, work.parent / "live.webm") if kind == "unstated" else made)


def test_the_recognition_copy_keeps_the_times_after_a_gap(work: Path, gapped: Path) -> None:
    prepared = prepare_recognition(gapped, work, POLICY)
    assert abs((prepared.output.duration_ms or 0) - 80_000) < 100
    assert [round(_heard(prepared.path, at), -2) for at in (2000, 40_000, 77_000)] == [300, 0, 1200]


def test_an_edit_after_a_gap_hits_what_a_player_shows_there(work: Path, gapped: Path) -> None:
    """The range was read off a player: 77 s is in the second talk. All of it is kept but
    that second."""
    options = edits.parse({"operations": [{"start_ms": 77_000, "end_ms": 78_000}], "output": {"preset": "archive"}})
    done = edit(gapped, work, options, POLICY)
    assert abs((done.source.duration_ms or 0) - 80_000) < 100
    heard = [round(_heard(done.output.path, at), -2) for at in (2000, 40_000, 76_000, 77_200, 78_500)]
    assert heard == [300, 0, 1200, 0, 1200]


def test_an_edit_keeps_the_talk_after_a_long_pause(work: Path) -> None:
    """The source states no length, and its samples alone are a tenth of its timeline."""
    made = media_samples.talks(work.parent / "t.webm", (20, 300), (400, 0), (20, 1200))
    live = media_samples.unstated_length(made, work.parent / "live.webm")
    assert live.stat().st_size / 250 < 440  # 2 kbit/s: the bound of a length nobody states
    with pytest.raises(MediaRefused) as caught:
        _edited_ms(_input(work, live))
    assert caught.value.code == "media_check_failed" and "2 kbit/s" in caught.value.message
    assert abs(_edited_ms(_input(work, made)) - 439_000) < 300


def test_a_clock_that_goes_back_drops_nothing(work: Path) -> None:
    """Two recordings joined: the second starts at 0 again."""
    joined = work.parent / "joined.ogg"
    parts = [media_samples.talks(work.parent / f"{hz}.ogg", (5, hz)).read_bytes() for hz in (300, 1200)]
    joined.write_bytes(b"".join(parts))
    source = _input(work, joined)
    prepared = prepare_recognition(source, work, POLICY)
    assert [round(_heard(prepared.path, at), -2) for at in (2000, 8000)] == [300, 1200]
    assert abs(_edited_ms(source) - 9000) < 100 and abs(_converted_ms(source) - 10_000) < 100


@pytest.fixture(params=[8, 64])
def thread_stack_mb(request: pytest.FixtureRequest) -> Iterator[None]:
    """The stack limit of the machine: usually 8 MB, more on some (16 MB on GitHub's runners)."""
    before = resource.getrlimit(resource.RLIMIT_STACK)
    wanted = request.param << 20
    if before[1] != resource.RLIM_INFINITY:
        wanted = min(wanted, before[1])
    resource.setrlimit(resource.RLIMIT_STACK, (wanted, before[1]))
    yield
    resource.setrlimit(resource.RLIMIT_STACK, before)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="macOS ignores the address space limit")
@pytest.mark.usefixtures("thread_stack_mb")
@pytest.mark.parametrize(("what", "fits", "too_long"), [("transcription", 3600, 9000), ("edit", 600, 1200)])
def test_the_gaps_that_fit_in_the_default_memory(work: Path, what: str, fits: int, too_long: int) -> None:
    """As ``MEDIA_TOOL_MEMORY_MB`` documents them, of stereo FLAC: the decoder that takes most."""

    def made_ms(gap_secs: int) -> int:
        mono = media_samples.gapped(work.parent / "mono.mka", 2, gap_secs)
        source = work / "input"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(mono), "-ac", "2", "-c:a", "flac", "-f", "matroska", str(source)],
            check=True,
        )
        with source.open("ab") as file:
            file.truncate(20_000_000)  # its size allows the length
        if what == "edit":
            return _edited_ms(source) + 1000
        return prepare_recognition(source, work, POLICY).output.duration_ms or 0

    assert abs(made_ms(fits) - (fits + 2) * 1000) < 300
    with pytest.raises(MediaRefused) as caught:
        made_ms(too_long)
    assert caught.value.code == "media_limit_exceeded"


def test_a_clock_that_goes_back_inside_a_file_drops_nothing(work: Path) -> None:
    """ffmpeg alone trims what overlaps: here 8 of 20 seconds."""
    made = media_samples.talks(work.parent / "back.webm", (10, 300), (10, 1200))
    source = _input(work, media_samples.clock_set_back(made, 10, 8))
    prepared = prepare_recognition(source, work, POLICY)
    assert abs((prepared.output.duration_ms or 0) - 20_000) < 100
    assert [round(_heard(prepared.path, at), -2) for at in (9000, 11_000, 19_000)] == [300, 1200, 1200]


@pytest.mark.parametrize("fmt", ["wav", "flac", "ogg", "webm", "video"])
def test_a_recording_without_gaps_is_copied_byte_for_byte_as_before(
    work: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    made = work.parent / ("v.mp4" if fmt == "video" else f"v.{fmt}")
    if fmt == "video":
        media_samples.video(made)
    elif fmt in ("ogg", "webm"):
        media_samples.voice(made, kbps=24)
    else:
        media_samples.tone(made, secs=5, fmt=fmt)
    source = _input(work, made)
    filled = prepare_recognition(source, work, POLICY).path.read_bytes()
    monkeypatch.setattr(Reading, "filters", lambda *a: "anull")
    monkeypatch.setattr(presets, "converted", lambda *a: "anull")
    assert prepare_recognition(source, work, POLICY).path.read_bytes() == filled


def test_audio_that_starts_after_the_picture_is_silent_until_then(work: Path) -> None:
    made = work.parent / "late.mkv"
    media_samples.late_audio(made, secs=4, late_secs=1.5)
    prepared = prepare_recognition(_input(work, made), work, POLICY)
    assert abs((prepared.output.duration_ms or 0) - 5500) < 100
    assert _heard(prepared.path, 0) == 0 < _heard(prepared.path, 1600)


def test_late_audio_that_goes_on_after_the_stated_length(work: Path) -> None:
    """The header says 10 s; the audio goes from 3 s to 63 s, as the packets tell."""
    made = media_samples.late_audio(work.parent / "late.mkv", secs=60, late_secs=3)
    source = _input(work, media_samples.claim(made, 10))
    assert abs(_edited_ms(source) - 62_000) < 100  # less the second that is cut
    assert abs((prepare_recognition(source, work, POLICY).output.duration_ms or 0) - 63_000) < 100


@pytest.mark.parametrize("fill", [Reading().filters(5000), f"{converted(16_000, 1, 's16')},{Reading().filters(5000)}"])
def test_a_jump_is_filled_up_to_where_the_run_stops_and_no_further(work: Path, fill: str) -> None:
    """ffmpeg holds a gap's silence in memory: an hour of it would not fit."""
    made = media_samples.gapped(work.parent / "far.mka", 2, 20_000)
    written = work.parent / "all.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(made), "-af", fill, "-f", "flac", str(written)], check=True)
    assert abs((media_probe.probe(written, work.parent, POLICY).duration_ms or 0) - 5000) < 50


def test_a_sample_rate_change_keeps_every_sample(work: Path) -> None:
    source = _input(work, media_samples.rate_change(work.parent / "r.mp3"))
    assert abs((prepare_recognition(source, work, POLICY).output.duration_ms or 0) - 5000) < 250
    assert abs(_edited_ms(source) - 4000) < 250


# -- what the bound is for --------------------------------------------------------------------


def _stream(codec: str) -> AudioStream:
    return AudioStream(index=0, codec=codec, sample_rate=48_000, channels=1, duration_ms=None)


def _info(codec: str, duration_ms: int | None, estimated: bool = False) -> MediaInfo:
    return MediaInfo("webm", duration_ms, 1, (_stream(codec),), False, duration_estimated=estimated)


def test_the_time_stays_in_proportion_to_the_size() -> None:
    five_hours = 5 * 3_600_000
    for size in (1_000, 10_000, 100_000):
        assert POLICY.budget_secs(_info("opus", five_hours), size) == pytest.approx(size / 25)
        assert POLICY.budget_secs(_info("opus", None), size) == pytest.approx(size / 250)
        assert POLICY.budget_secs(_info("amr_nb", five_hours, estimated=True), size) == pytest.approx(size / 250)
        assert POLICY.budget_secs(_info("flac", five_hours), size) == pytest.approx(size / 2000)
    assert POLICY.budget_secs(_info("opus", five_hours), 10**9) == five_hours / 1000
    assert POLICY.budget_secs(_info("opus", None), 10**9) == POLICY.max_duration_secs


def test_the_bound_is_of_the_stream_that_is_read() -> None:
    """One Opus track does not lower the bound of the other."""
    both = MediaInfo("webm", None, 2, (_stream("opus"), _stream("aac")), False)
    assert [POLICY.lowest_kbps(both, index) for index in (0, 1)] == [media_policy.VOICE_KBPS, 16]
    assert POLICY.lowest_kbps(both, 2) == 16  # refused later: there is no such stream


@pytest.mark.parametrize(
    ("channels", "stated", "kbps"), [(1, 60_000, 0.2), (2, 60_000, 0.2), (8, 60_000, 1.6), (8, None, 16)]
)
def test_the_bound_grows_with_the_channels_a_split_would_write(channels: int, stated: int | None, kbps: float) -> None:
    info = MediaInfo("webm", stated, 1, (AudioStream(0, "opus", 48_000, channels, None),), False)
    assert POLICY.lowest_kbps(info) == pytest.approx(kbps)


def test_a_lower_setting_holds_for_voice_too() -> None:
    assert MediaPolicy().lowest_kbps(_info("mp3", None)) == 8
    assert MediaPolicy(min_bitrate_kbps=4).lowest_kbps(_info("mp3", None)) == 4
    policy = MediaPolicy(min_bitrate_kbps=1)
    assert policy.lowest_kbps(_info("opus", None)) == 1
    assert policy.lowest_kbps(_info("opus", 1000)) == media_policy.VOICE_STATED_KBPS


def _no_tool(call: Any, io: Any, stop: Any = None) -> Any:
    raise AssertionError("nothing is encoded")


def test_a_few_kilobytes_that_claim_hours_are_refused_before_anything_is_encoded(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _input(work, media_samples.jump(work.parent / "jump.webm", gap_secs=5 * 3600))
    size = source.stat().st_size
    assert size < 40_000
    assert (media_probe.probe(source, work, POLICY).duration_ms or 0) > 5 * 3_600_000
    monkeypatch.setattr(media_convert, "run_media_tool", _no_tool)
    monkeypatch.setattr(media_edit, "run_media_tool", _no_tool)
    for what in (_converted_ms, _edited_ms):
        with pytest.raises(MediaRefused) as caught:
            what(source)
        assert caught.value.code == "media_check_failed" and "0.2 kbit/s" in caught.value.message
        assert [p.name for p in work.iterdir()] == ["input"]
    # A clip of it is no more than its size allows.
    monkeypatch.undo()
    assert abs(_converted_ms(source, end_ms=60_000) - 60_000) < 500


def test_a_jump_gets_a_transcription_no_more_silence_than_its_size_allows(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _input(work, media_samples.jump(work.parent / "jump.webm", gap_secs=5 * 3600))
    wrote: list[int] = []
    real = presets.probe

    def seen(path: Path, *args: Any) -> MediaInfo:
        found = real(path, *args)
        wrote.append(found.duration_ms or 0)
        return found

    monkeypatch.setattr(presets, "probe", seen)
    with pytest.raises(MediaRefused) as caught:
        prepare_recognition(source, work, POLICY)
    assert caught.value.code == "media_check_failed" and "0.2 kbit/s" in caught.value.message
    assert max(wrote) < (source.stat().st_size / 25 * 1.01 + 3) * 1000
    assert [p.name for p in work.iterdir()] == ["input"]


@pytest.mark.parametrize("fmt", ["mp3", "flac", "m4a"])
def test_a_dense_recording_below_the_bound_is_still_transcribed(
    work: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    """It really holds more audio than the bound lets expect, and it has no gaps."""
    monkeypatch.setattr(media_policy, "MP3_KBPS", 400.0)
    policy = MediaPolicy(min_bitrate_kbps=400)
    codec = {"mp3": "libmp3lame", "flac": "flac", "m4a": "aac"}[fmt]
    source = _input(work, media_samples.encoded_tone(work.parent / f"d.{fmt}", codec, secs=30))
    assert abs((prepare_recognition(source, work, policy).output.duration_ms or 0) - 30_000) < 200
    with pytest.raises(MediaRefused) as caught:
        _converted_ms(source, policy=policy)
    assert caught.value.code == "media_check_failed"


def test_an_mp3_of_its_lowest_rate_is_converted(work: Path) -> None:
    made = work.parent / "low.mp3"
    media_samples.encoded_tone(made, "libmp3lame", 60, "-ar", "8000", "-b:a", "8k")
    assert _kbps(made, 60) < 9
    assert abs(_converted_ms(_input(work, made)) - 60_000) < 500


def test_the_message_names_the_bound_only_when_it_is_the_reason(work: Path) -> None:
    source = _input(work, media_samples.claiming_duration(work.parent / "s.mkv", claimed_secs=2, real_secs=8))
    with pytest.raises(MediaRefused) as caught:
        _converted_ms(source)
    assert caught.value.message == MEDIA_REFUSALS["media_check_failed"]
    # The header cuts nothing from a transcription.
    assert abs((prepare_recognition(source, work, POLICY).output.duration_ms or 0) - 8000) < 100


@pytest.mark.parametrize("what", [_converted_ms, _edited_ms])
def test_a_recording_is_never_cut_silently(work: Path, what: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file that holds more than the bound lets expect, with a length that is only
    estimated, fails: it does not succeed with the rest of the audio missing."""
    monkeypatch.setattr(media_policy, "VOICE_KBPS", 16.0)
    source = _input(work, media_samples.amr(work.parent / "v.amr", secs=40))
    with pytest.raises(MediaRefused) as caught:
        what(source)
    assert caught.value.code == "media_check_failed"
    assert [p.name for p in work.iterdir()] == ["input"]


def test_a_clip_that_ends_before_the_bound_is_fine(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media_policy, "VOICE_KBPS", 16.0)
    source = _input(work, media_samples.amr(work.parent / "v.amr", secs=40))
    assert abs(_converted_ms(source, start_ms=1000, end_ms=6000) - 5000) < 100


def test_longer_than_the_deployment_accepts_says_so(work: Path) -> None:
    source = _input(work, media_samples.amr(work.parent / "v.amr", secs=40))
    for what in (_converted_ms, _edited_ms):
        with pytest.raises(MediaRefused) as caught:
            what(source, policy=MediaPolicy(max_duration_secs=41 / 2))
        assert caught.value.code == "duration_too_long"
