"""Probe, checks and the recognition preset on synthetic media, hostile samples included.

Every hostile sample is refused with its fixed code, nothing is retried, and the
scratch directory holds nothing but the input afterwards.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from specivo_speech.core.errors import MEDIA_REFUSALS, MediaRefused, PermanentFileError
from specivo_speech.media import probe as media_probe
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import prepare_recognition
from specivo_speech.media.presets import RECOGNITION, verify
from specivo_speech.queue import failures
from tests import media_samples

POLICY = MediaPolicy()


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory


def _as_input(sample: Path, work: Path) -> Path:
    """The sample as the worker places it: ``input``, no extension."""
    target = work / "input"
    shutil.copyfile(sample, target)
    return target


def test_a_video_becomes_recognition_audio(tmp_path: Path, work: Path) -> None:
    source = _as_input(media_samples.video(tmp_path / "clip.mp4"), work)
    prepared = prepare_recognition(source, work, POLICY)
    assert prepared.source.has_video and prepared.source.container.startswith("mov")
    assert [(s.codec, s.sample_rate, s.channels) for s in prepared.source.audio] == [("aac", 44100, 2)]
    out = prepared.output.audio
    assert (prepared.output.stream_count, out[0].codec, out[0].sample_rate, out[0].channels) == (1, "flac", 16000, 1)
    assert abs((prepared.output.duration_ms or 0) - 2000) < 100
    assert not prepared.output.has_video
    # The tool's own output is gone; what was checked is a copy in a directory of its own.
    assert prepared.path.name == "recognition.flac" and prepared.path.parent.parent == work
    assert prepared.path.parent.name.startswith("checked-")
    assert sorted(p.name for p in work.iterdir()) == sorted(["input", prepared.path.parent.name])


def test_the_probe_is_stored_as_plain_json(tmp_path: Path, work: Path) -> None:
    source = _as_input(media_samples.tone(tmp_path / "t.wav", secs=1.5), work)
    info = media_probe.probe(source, work, POLICY)
    assert info.to_json() == {
        "container": "wav",
        "duration_ms": 1500,
        "stream_count": 1,
        "has_video": False,
        "audio_streams": [{"index": 0, "codec": "pcm_s16le", "sample_rate": 22050, "channels": 1, "duration_ms": 1500}],
    }


def test_a_file_whose_name_claims_another_container_is_read_by_its_content(tmp_path: Path, work: Path) -> None:
    """Names are never used: a FLAC file uploaded as ``speech.wav`` is FLAC."""
    source = _as_input(media_samples.tone(tmp_path / "speech.flac", fmt="flac"), work)
    assert prepare_recognition(source, work, POLICY).source.container == "flac"


# -- hostile samples ---------------------------------------------------------------------


def _outside(tmp_path: Path) -> Path:
    return media_samples.tone(tmp_path / "outside-scratch.wav")


HOSTILE: dict[str, tuple[Callable[[Path], Path], str]] = {
    "hls playlist to a local file and a URL": (
        lambda d: media_samples.hls_playlist(d / "list.m3u8", _outside(d)),
        "format_not_allowed",
    ),
    "concat script": (lambda d: media_samples.concat_script(d / "list.txt", _outside(d)), "format_not_allowed"),
    "playlist named like audio": (
        lambda d: media_samples.hls_playlist(d / "voice.mp3", _outside(d)),
        "format_not_allowed",
    ),
    "truncated mp4": (
        lambda d: media_samples.truncated(media_samples.video(d / "v.mp4"), d / "t.mp4"),
        "unsupported_input",
    ),
    "random bytes named mp3": (lambda d: _random(d / "noise.mp3"), "unsupported_input"),
    "video without audio": (lambda d: media_samples.video_without_audio(d / "silent.mp4"), "no_audio_stream"),
    "huge claimed duration": (
        lambda d: media_samples.claiming_duration(d / "long.mkv", claimed_secs=100 * 3600),
        "duration_too_long",
    ),
    "claimed duration the content lacks": (
        lambda d: media_samples.claiming_duration(d / "short.mkv", claimed_secs=600),
        "media_check_failed",
    ),
    "too many streams": (lambda d: media_samples.many_streams(d / "many.mkv", 17), "too_many_streams"),
}


def _random(target: Path) -> Path:
    target.write_bytes(bytes(range(256)) * 64)
    return target


@pytest.mark.parametrize("name", list(HOSTILE))
def test_hostile_samples_are_refused_with_a_fixed_code(name: str, tmp_path: Path, work: Path) -> None:
    make, code = HOSTILE[name]
    source = _as_input(make(tmp_path), work)
    with pytest.raises(MediaRefused) as info:
        prepare_recognition(source, work, POLICY)
    assert info.value.code == code
    assert sorted(p.name for p in work.iterdir()) == ["input"], "no partial output"
    error = failures.client_error(info.value)
    assert error == {"code": code, "message": MEDIA_REFUSALS[code], "retryable": False}


def test_an_oversized_file_is_refused_before_any_tool_runs(tmp_path: Path, work: Path) -> None:
    source = _as_input(media_samples.tone(tmp_path / "t.wav", secs=2), work)
    with pytest.raises(MediaRefused) as info:
        prepare_recognition(source, work, MediaPolicy(max_input_bytes=1024))
    assert info.value.code == "file_too_large"


def test_a_conversion_over_its_time_limit_is_refused(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.media import presets

    template = presets._template
    # Read the input at its own pace (30 s), far past a 0.5 s limit.
    monkeypatch.setattr(presets, "_template", lambda *a: ["-re", *template(*a)])
    source = _as_input(media_samples.tone(tmp_path / "t.wav", secs=30), work)
    with pytest.raises(MediaRefused) as info:
        prepare_recognition(source, work, MediaPolicy(timeout_secs=0.5, timeout_factor=0))
    assert info.value.code == "media_limit_exceeded"
    assert sorted(p.name for p in work.iterdir()) == ["input"]


def test_a_recording_over_the_duration_limit_is_refused(tmp_path: Path, work: Path) -> None:
    """Refused by its probed duration; ``-t`` caps the conversion in any case."""
    source = _as_input(media_samples.tone(tmp_path / "t.wav", secs=3), work)
    with pytest.raises(MediaRefused) as info:
        prepare_recognition(source, work, MediaPolicy(max_duration_secs=2))
    assert info.value.code == "duration_too_long"


def test_refusals_are_permanent_errors() -> None:
    assert isinstance(MediaRefused("no_audio_stream"), PermanentFileError)
    with pytest.raises(ValueError):
        MediaRefused("something_else")


@pytest.mark.parametrize(
    ("change", "source_ms", "estimated", "code"),
    [
        ({}, 5000, False, None),
        ({"codec": "mp3"}, 5000, False, "media_check_failed"),
        ({"sample_rate": 8000}, 5000, False, "media_check_failed"),
        ({"duration_ms": 2400}, 5000, False, "media_check_failed"),  # less than half the claim
        ({"duration_ms": 2600}, 5000, False, None),  # lenient: more than half
        ({"duration_ms": 2400}, 5000, True, None),  # an estimate is not held against it
        ({"duration_ms": 2400}, None, False, None),  # nothing to compare
        ({"duration_ms": 3_601_000}, None, False, "duration_too_long"),  # over the longest accepted
    ],
)
def test_the_output_check(change: dict, source_ms: int | None, estimated: bool, code: str | None) -> None:
    stream = {"index": 0, "codec": "flac", "sample_rate": 16000, "channels": 1, "duration_ms": 5000}
    stream.update(change)
    duration = stream["duration_ms"]
    out = media_probe.MediaInfo("flac", duration, 1, (media_probe.AudioStream(**stream),), False)
    source = media_probe.MediaInfo("mp3", source_ms, 1, (), False, duration_estimated=estimated)
    if code:
        with pytest.raises(MediaRefused) as info:
            verify(RECOGNITION, out, source, 3600)
        assert info.value.code == code
    else:
        verify(RECOGNITION, out, source, 3600)


@pytest.mark.skipif(not media_samples.has_encoder("libmp3lame"), reason="ffmpeg without an MP3 encoder")
def test_an_mp3_whose_duration_is_only_estimated(tmp_path: Path, work: Path) -> None:
    """ffprobe guesses about 25 s for 32 s of audio; the conversion is not failed for
    it, and the stored duration is the real one."""
    source = _as_input(media_samples.vbr_mp3(tmp_path / "talk.mp3"), work)
    info = media_probe.probe(source, work, POLICY)
    assert info.duration_estimated and info.duration_ms is not None and info.duration_ms < 28_000
    prepared = prepare_recognition(source, work, POLICY)
    assert abs((prepared.output.duration_ms or 0) - 32_000) < 500
    assert prepared.source.duration_ms == prepared.output.duration_ms and not prepared.source.duration_estimated


def test_raw_aac_has_an_estimated_duration(tmp_path: Path, work: Path) -> None:
    source = _as_input(media_samples.adts_aac(tmp_path / "phrase.aac"), work)
    prepared = prepare_recognition(source, work, POLICY)
    assert prepared.source.container == "aac"
    assert abs((prepared.output.duration_ms or 0) - 3000) < 200


def test_a_video_is_probed_from_its_headers_and_timed_by_its_output(tmp_path: Path, work: Path) -> None:
    """No video frame is decoded: the first probe reads headers only (it still opens the
    video stream's decoder and parses its codec header), and there is no full probe."""
    source = _as_input(media_samples.video(tmp_path / "clip.mp4"), work)
    info = media_probe.probe(source, work, POLICY)
    assert info.has_video and info.stream_count == 2
    prepared = prepare_recognition(source, work, POLICY)
    assert prepared.source.duration_ms == prepared.output.duration_ms


def test_an_unknown_duration_is_budgeted_from_the_size() -> None:
    unknown = media_probe.MediaInfo("mov,mp4", None, 2, (), True)
    assert MediaPolicy(min_bitrate_kbps=16).budget_secs(unknown, 2_000_000) == 1000.0
    assert MediaPolicy(max_duration_secs=600).budget_secs(unknown, 2_000_000) == 600
    known = media_probe.MediaInfo("wav", 4000, 1, (), False)
    assert MediaPolicy().budget_secs(known, 2_000_000) == 4.0
    estimated = media_probe.MediaInfo("mp3", 4000, 1, (), False, duration_estimated=True)
    assert MediaPolicy().budget_secs(estimated, 2_000_000) == 1000.0


def test_a_claimed_duration_never_buys_more_time_than_the_size_can_hold() -> None:
    """A 2 MB file whose header claims five hours gets the time of 2 MB at the lowest
    bit rate (1000 s), not five hours; the base time of a conversion stays the floor."""
    claims_hours = media_probe.MediaInfo("wav", 5 * 3600 * 1000, 1, (), False)
    policy = MediaPolicy(min_bitrate_kbps=16)
    assert policy.budget_secs(claims_hours, 2_000_000) == 1000.0
    assert policy.budget_secs(claims_hours, 0) == 0
    assert policy.convert_limits(policy.budget_secs(claims_hours, 0), 1024).wall_secs == policy.timeout_secs
