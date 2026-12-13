"""Voice messages of very low bit rate: accepted whole, while a small file that claims hours
still gets no more than its size allows. Real ffmpeg on synthetic audio; no database."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from specivo_speech.core import conversions, edits
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import policy as media_policy
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import convert
from specivo_speech.media.edit import edit
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import prepare_recognition
from specivo_speech.media.probe import AudioStream, MediaInfo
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


# -- what the bound is for --------------------------------------------------------------------


def _info(codec: str, duration_ms: int | None, estimated: bool = False) -> MediaInfo:
    stream = AudioStream(index=0, codec=codec, sample_rate=48_000, channels=1, duration_ms=None)
    return MediaInfo("webm", duration_ms, 1, (stream,), False, duration_estimated=estimated)


def test_the_time_stays_in_proportion_to_the_size() -> None:
    five_hours = 5 * 3_600_000
    for size in (1_000, 10_000, 100_000):
        assert POLICY.budget_secs(_info("opus", five_hours), size) == pytest.approx(size / 25)
        assert POLICY.budget_secs(_info("opus", None), size) == pytest.approx(size / 250)
        assert POLICY.budget_secs(_info("amr_nb", five_hours, estimated=True), size) == pytest.approx(size / 250)
        assert POLICY.budget_secs(_info("flac", five_hours), size) == pytest.approx(size / 2000)
    assert POLICY.budget_secs(_info("opus", five_hours), 10**9) == five_hours / 1000
    assert POLICY.budget_secs(_info("opus", None), 10**9) == POLICY.max_duration_secs


def test_a_lower_setting_holds_for_voice_too() -> None:
    policy = MediaPolicy(min_bitrate_kbps=1)
    assert policy.lowest_kbps(_info("opus", None)) == 1
    assert policy.lowest_kbps(_info("opus", 1000)) == media_policy.VOICE_STATED_KBPS


def test_a_few_kilobytes_that_claim_hours_are_refused_before_hours_are_written(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The silence of a jump in the timestamps is written up to what the size allows, and the
    output fails: nothing of it is kept."""
    source = _input(work, media_samples.jump(work.parent / "jump.webm", gap_secs=5 * 3600))
    size = source.stat().st_size
    assert size < 40_000
    assert (media_probe.probe(source, work, POLICY).duration_ms or 0) > 5 * 3_600_000
    with pytest.raises(MediaRefused) as caught:
        _converted_ms(source)
    assert caught.value.code == "media_check_failed"
    assert int(caught.value.detail.split()[1]) < (size / 25 * 1.01 + 3) * 1000
    assert [p.name for p in work.iterdir()] == ["input"]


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
