"""Custom output formats and edits of one output per channel, in the media package.

Real ffmpeg on synthetic recordings; no database. What an output holds is measured here by
frequency (``tests.audio_content``), apart from the service's own check.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import numpy as np
import pytest

from specivo_speech.core import conversions, edits, output_formats
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import edit as media_edit
from specivo_speech.media import edit_audio
from specivo_speech.media.convert import convert
from specivo_speech.media.edit import Edited, edit
from specivo_speech.media.policy import MediaPolicy
from tests import audio_content, media_samples
from tests.audio_content import LEFT_HZ, ONSET_MS, RIGHT_HZ, SECRET_HZ, decode, level, onset_ms, peak

POLICY = MediaPolicy(threads=1)
BEEP_HZ = 1000

# Each codec and container, with the highest and the lowest it takes.
FORMATS = [
    {"codec": "opus"},
    {"codec": "opus", "container": "ogg", "sample_rate": 16000, "bitrate_kbps": 24},
    {"codec": "opus", "sample_rate": 48000, "bitrate_kbps": 128},
    {"codec": "aac"},
    {"codec": "aac", "sample_rate": 22050, "bitrate_kbps": 48},
    {"codec": "aac", "sample_rate": 48000, "bitrate_kbps": 256},
    {"codec": "mp3"},
    {"codec": "mp3", "sample_rate": 16000, "bitrate_kbps": 48},
    {"codec": "mp3", "sample_rate": 24000, "bitrate_kbps": 160},
    {"codec": "mp3", "sample_rate": 48000, "bitrate_kbps": 320},
    {"codec": "flac"},
    {"codec": "flac", "sample_rate": 8000},
    {"codec": "pcm_s16le"},
    {"codec": "pcm_s16le", "sample_rate": 16000},
]


def _name(fmt: dict) -> str:
    return "-".join(str(v) for v in fmt.values())


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory.resolve()


def _input(work: Path, audio: np.ndarray) -> Path:
    return audio_content.write(work / "input", audio)


def _left(work: Path) -> list[str]:
    return sorted(p.name for p in work.iterdir())


def _ffprobe(path: Path, entries: str) -> str:
    command = ["ffprobe", "-v", "error", "-show_entries", entries, "-of", "default=nw=1", str(path)]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout


def _edit(source: Path, *ranges: dict, **more) -> Edited:
    return edit(source, source.parent, edits.parse({"operations": list(ranges), **more}), POLICY)


# -- conversions ---------------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", FORMATS, ids=_name)
@pytest.mark.parametrize("channels", ["mono", "keep"])
def test_a_conversion_to_each_format_keeps_the_sound_in_its_place(work: Path, fmt: dict, channels: str) -> None:
    source = _input(work, audio_content.recording())
    (done,) = convert(source, work, conversions.parse({"format": fmt, "channels": channels}), POLICY).outputs
    asked = output_formats.CODECS[output_formats.Codec(fmt["codec"])]
    shown = done.format.describe()
    count = 1 if channels == "mono" else 2
    assert (shown["codec"], shown["channels"], shown["container"]) == (
        fmt["codec"], count, fmt.get("container", asked.containers[0]),
    )  # fmt: skip
    rate = 48000 if fmt["codec"] == "opus" else fmt.get("sample_rate", asked.default_rate or 48000)
    assert shown["sample_rate"] == rate
    default = asked.kbps_per_channel * count if asked.kbps_per_channel else None
    assert shown.get("bitrate_kbps") == fmt.get("bitrate_kbps", default)
    assert abs((done.info.duration_ms or 0) - 6000) <= 50
    audio = decode(done.path)
    assert audio.shape[1] == count and abs(len(audio) / 48 - 6000) <= 50
    assert abs(onset_ms(audio, ONSET_MS - 100) - ONSET_MS) <= 5  # no encoder delay is left in
    own = {0: LEFT_HZ, 1: RIGHT_HZ}
    for channel in range(count):
        loud = [LEFT_HZ, RIGHT_HZ] if channels == "mono" else [own[channel]]
        assert all(level(audio[:, channel], hertz, 1000, 4000) > -20 for hertz in loud)
        # At 12 kbit/s a channel, Opus keeps a trace of one channel in the other.
        other = [level(audio[:, channel], h, 1000, 4000) for h in {LEFT_HZ, RIGHT_HZ} - set(loud)]
        assert all(found < (-30 if fmt.get("bitrate_kbps") == 24 else -50) for found in other), other


@pytest.mark.parametrize("fmt", [{"codec": c} for c in output_formats.Codec], ids=_name)
def test_a_clip_and_a_split_in_each_format(work: Path, fmt: dict) -> None:
    source = _input(work, audio_content.recording(secrets=((0, 0, 900), (1, 2100, 4000))))
    given = {"format": fmt, "channels": "split", "start_ms": 1000, "end_ms": 2000}
    done = convert(source, work, conversions.parse(given), POLICY)
    assert [o.channel for o in done.outputs] == [0, 1]
    for output, own, other in zip(done.outputs, (LEFT_HZ, RIGHT_HZ), (RIGHT_HZ, LEFT_HZ), strict=True):
        audio = decode(output.path)
        assert abs(len(audio) / 48 - 1000) <= 50 and audio.shape[1] == 1
        assert level(audio[:, 0], own, 100, 900) > -15
        assert level(audio[:, 0], other, 100, 900) < -60
        assert level(audio[:, 0], SECRET_HZ, 100, 900) < -60  # from outside the clip


@pytest.mark.parametrize(("codec", "count"), [("flac", 6), ("pcm_s16le", 6), ("mp3", 2), ("opus", 2), ("aac", 2)])
def test_keep_holds_the_channels_the_format_takes(work: Path, codec: str, count: int) -> None:
    tones = (300, 500, 700, 900, 1100, 1300)
    source = _input(work, audio_content.recording(channels=tones) * 0.5)
    options = conversions.parse({"format": {"codec": codec}, "channels": "keep"})
    (done,) = convert(source, work, options, POLICY).outputs
    edited = _edit(source, {"start_ms": 1000, "end_ms": 1600}, output={"format": {"codec": codec}})
    for output in (done, edited.output):
        audio = decode(output.path)
        assert audio.shape[1] == output.format.channels == count
        if count == 6:  # each in its place, none mixed into another
            assert all(level(audio[:, c], hertz, 2000, 4000) > -20 for c, hertz in enumerate(tones))
            assert all(level(audio[:, c], tones[c - 1], 2000, 4000) < -60 for c in range(6))


@pytest.mark.parametrize("codec", ["opus", "aac", "mp3"])
def test_speech_loudness_works_for_every_lossy_format(work: Path, codec: str) -> None:
    source = _input(work, audio_content.recording() * 0.1)
    options = conversions.parse({"format": {"codec": codec}, "loudness": "speech"})
    (done,) = convert(source, work, options, POLICY).outputs
    audio = decode(done.path)[:, 0]
    assert level(audio, LEFT_HZ, 1000, 4000) > -25  # about -36 before


@pytest.mark.parametrize("container", [{"codec": c} for c in ("mp3", "pcm_s16le", "opus", "aac", "flac")], ids=_name)
def test_an_output_is_reproducible_and_holds_no_metadata(work: Path, container: dict) -> None:
    made = work.parent / "tagged.flac"
    plain = audio_content.write(work.parent / "plain.wav", audio_content.recording())
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(plain)]
    tags = ["-metadata", "title=Private title", "-metadata", "artist=Private artist"]
    subprocess.run([*command, *tags, "-c:a", "flac", str(made)], check=True)
    source = work / "input"
    source.write_bytes(made.read_bytes())
    digests = set()
    for _ in range(2):
        (done,) = convert(source, work, conversions.parse({"format": container}), POLICY).outputs
        content = done.path.read_bytes()
        digests.add(hashlib.sha256(content).hexdigest())
        # No text of the source, and no version of the libraries that wrote it.
        assert b"Private" not in content and b"Lavf6" not in content and b"Lavc6" not in content
        assert not content.startswith(b"ID3") and content[-128:-125] != b"TAG"
        tags_found = [line for line in _ffprobe(done.path, "format_tags:stream_tags").splitlines() if "Private" in line]
        assert not tags_found
    assert len(digests) == 1


def test_a_wave_file_of_more_than_four_gigabytes_is_written_as_rf64(work: Path) -> None:
    """The header keeps room for it (``-rf64 auto``): the size of a small file is in its RIFF header."""
    source = _input(work, audio_content.recording())
    (done,) = convert(source, work, conversions.parse({"format": {"codec": "pcm_s16le"}}), POLICY).outputs
    head = done.path.read_bytes()[:48]
    assert head[:4] == b"RIFF" and int.from_bytes(head[4:8], "little") == done.path.stat().st_size - 8
    assert head[12:16] == b"JUNK" and int.from_bytes(head[16:20], "little") == 28


# -- edits -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", FORMATS, ids=_name)
@pytest.mark.parametrize("channels", ["mono", "keep"])
@pytest.mark.parametrize("fade_ms", [0, 20])
def test_an_edit_to_each_format_removes_what_it_should(work: Path, fmt: dict, channels: str, fade_ms: int) -> None:
    secrets = ((0, 1000, 1600), (1, 1000, 1600), (0, 2000, 2600), (1, 3500, 4000))
    source = _input(work, audio_content.recording(secrets=secrets))
    done = _edit(
        source,
        {"start_ms": 1000, "end_ms": 1600},
        {"action": "beep", "start_ms": 2000, "end_ms": 2600},
        {"action": "cut", "start_ms": 3500, "end_ms": 4000},
        output={"format": fmt, "channels": channels},
        fade_ms=fade_ms,
    )
    assert done.preset == "custom" and done.windows == 2
    assert done.verification["beep_min_tone_share"] >= edits.BEEP_MIN_TONE_SHARE
    audio = decode(done.output.path)
    guard = _guard({"format": fmt})
    assert peak(done.output.path, 1000 + guard, 1600 - guard) <= -80
    edge = guard + fade_ms + 5
    assert abs(len(audio) / 48 - 5500) <= edits.CUT_TOLERANCE_MS
    assert abs(onset_ms(audio, ONSET_MS - 600) - (ONSET_MS - 500)) <= 5  # what follows the cut moved by its length
    for channel in range(audio.shape[1]):
        one = audio[:, channel]
        assert abs(level(one, BEEP_HZ, 2000 + edge, 2600 - edge) - -18) < 3
        own = LEFT_HZ if channel == 0 else RIGHT_HZ
        assert level(one, own, 2000 + edge, 2600 - edge) < -40
        assert level(one, own, 200, 800) > -20 and level(one, own, 2800, 3300) > -20
        for start in range(0, 5400, 100):  # the secret is nowhere
            assert level(one, SECRET_HZ, start, start + 100) < -40, (channel, start)


GUARDED = [
    {"preset": "playback-aac"},
    {"preset": "playback"},
    *(
        {"format": {"codec": "aac", "sample_rate": rate}}
        for rate in output_formats.CODECS[output_formats.Codec.AAC].rates
    ),
    {"format": {"codec": "mp3", "sample_rate": 16000, "bitrate_kbps": 48}},
    {"format": {"codec": "mp3"}},
    {"format": {"codec": "opus", "sample_rate": 16000, "bitrate_kbps": 24}},
]


def _guarded_name(output: dict) -> str:
    return str(output.get("preset") or _name(output["format"]))


def _guard(output: dict) -> int:
    asked = edits.parse({"operations": [{"start_ms": 0, "end_ms": 999}], "output": output}).output
    return edits.guard_ms(edits.resolve(asked, None, None))


@pytest.mark.parametrize("output", GUARDED, ids=_guarded_name)
@pytest.mark.parametrize("fade_ms", [0, 20])
def test_a_range_anywhere_in_the_codecs_frame_passes_its_check(work: Path, output: dict, fade_ms: int) -> None:
    """How far a codec spreads the kept sound into a range depends on where in a frame its edges
    fall, which round positions do not show: a correct edit must pass at every one."""
    audio, ranges = audio_content.unaligned(75, 400)
    given = [{"start_ms": start, "end_ms": end} for start, end in ranges]
    done = _edit(_input(work, audio), *given, output=output, fade_ms=fade_ms)
    assert done.windows == 75


@pytest.mark.parametrize("output", GUARDED, ids=_guarded_name)
def test_the_check_finds_a_range_that_is_not_or_wrongly_silenced(work: Path, monkeypatch, output: dict) -> None:
    """The guard leaves out what the codec spreads, not a mistake: sound left in a range of the
    shortest length, or a range silenced off its place by more than the guard, fails the edit."""
    guard, real = _guard(output), edit_audio.render
    shortest = 2 * guard + edits.MIN_MEASURED_MS
    source = _input(work, 2 * audio_content.recording(channels=(LEFT_HZ,)))
    _edit(source, {"start_ms": 1013, "end_ms": 1013 + shortest}, output=output)  # done right, it passes
    with pytest.raises(MediaRefused) as caught:
        _edit(source, {"start_ms": 1013, "end_ms": 1012 + shortest}, output=output)
    assert caught.value.code == "range_too_short"

    def shifted(by_ms: int | None):
        def render(fd, layout, ranges, effect, stop=None):
            moved = [edits.Range(r.start_ms + by_ms, r.end_ms + by_ms, r.action) for r in ranges] if by_ms else []
            return real(fd, layout, moved, effect, stop)

        return render

    for by_ms, length in ((None, shortest), (None, 600), (guard + 5, 600), (-guard - 5, 600), (guard + 5, shortest)):
        monkeypatch.setattr(edit_audio, "render", shifted(by_ms))
        with pytest.raises(MediaRefused) as caught:
            _edit(source, {"start_ms": 1013, "end_ms": 1013 + length}, output=output, fade_ms=0)
        assert caught.value.code == "media_check_failed" and "peaks at" in caught.value.detail, (by_ms, length)


@pytest.mark.parametrize(
    "output",
    [{"preset": p} for p in ("same", "playback", "playback-aac", "recognition", "archive")]
    + [{"format": {"codec": c}} for c in output_formats.Codec],
    ids=lambda o: str(o.get("preset") or o["format"]["codec"]),
)
@pytest.mark.parametrize("action", ["silence", "beep", "cut"])
def test_a_secret_in_one_channel_is_gone_from_every_output(work: Path, output: dict, action: str) -> None:
    """A range is applied to every channel: a word that leaked into one of them is gone too."""
    source = _input(work, audio_content.recording(secrets=((1, 2000, 2500),)))
    before = decode(source)
    assert level(before[:, 1], SECRET_HZ, 2000, 2500) > -15 and level(before[:, 0], SECRET_HZ, 2000, 2500) < -60
    ranges = {"action": action, "start_ms": 1980, "end_ms": 2520}
    done = _edit(source, ranges, output={**output, "channels": "split"})
    assert [o.channel for o in done.outputs] == [0, 1]
    assert {o.format.channels for o in done.outputs} == {1} and len({o.path for o in done.outputs}) == 2
    assert len({o.info.duration_ms for o in done.outputs}) == 1
    length = 5460 if action == "cut" else 6000
    for item, own, other in zip(done.outputs, (LEFT_HZ, RIGHT_HZ), (RIGHT_HZ, LEFT_HZ), strict=True):
        audio = decode(item.path)
        assert audio.shape[1] == 1 and abs(len(audio) / 48 - length) <= edits.CUT_TOLERANCE_MS
        one = audio[:, 0]
        assert level(one, own, 500, 1500) > -15 and level(one, other, 500, 1500) < -60  # its own channel only
        assert all(level(one, SECRET_HZ, start, start + 100) < -40 for start in range(0, 5300, 50))


def test_one_channel_that_fails_its_check_fails_the_edit_and_leaves_nothing(work: Path, monkeypatch) -> None:
    source = _input(work, audio_content.recording())
    real, calls = edit_audio.render, []

    def second_is_not_edited(fd, layout, ranges, effect, stop=None):
        calls.append(1)
        if len(calls) == 1:
            real(fd, layout, ranges, effect, stop)

    monkeypatch.setattr(edit_audio, "render", second_is_not_edited)
    with pytest.raises(MediaRefused) as caught:
        _edit(source, {"start_ms": 1000, "end_ms": 2000}, output={"preset": "archive", "channels": "split"})
    assert caught.value.code == "media_check_failed" and "peaks at" in caught.value.detail
    assert len(calls) == 2 and _left(work) == ["input"]


def test_channels_of_different_length_have_no_shared_time_map(work: Path, monkeypatch) -> None:
    source = _input(work, audio_content.recording())
    real, calls = media_edit._decode, []

    def second_is_shorter(run, source, plan, channel):
        fd, seconds = real(run, source, plan, channel)
        calls.append(channel)
        if channel == 1:
            media_edit.os.ftruncate(fd, 5 * 48000 * 2 + 48000)
        return fd, seconds

    monkeypatch.setattr(media_edit, "_decode", second_is_shorter)
    monkeypatch.setattr(media_edit, "check_whole", lambda *_: None)
    with pytest.raises(MediaRefused) as caught:
        _edit(source, {"start_ms": 1000, "end_ms": 2000}, output={"channels": "split"})
    assert caught.value.code == "media_check_failed" and "channels of" in caught.value.detail
    assert calls == [0, 1] and _left(work) == ["input"]


def test_the_outputs_share_one_allowance(work: Path) -> None:
    source = _input(work, audio_content.recording(channels=(400, 600, 800, 1000)))
    options = edits.parse(
        {
            "operations": [{"start_ms": 1000, "end_ms": 2000}],
            "output": {"format": {"codec": "pcm_s16le"}, "channels": "split"},
        }
    )
    enough = edit(source, work, options, POLICY)
    assert len(enough.outputs) == 4
    used = sum(o.path.stat().st_size for o in enough.outputs)
    for output in enough.outputs:
        output.path.unlink()
    media_edit._remove(work)
    tight = MediaPolicy(threads=1, max_output_bytes=used - 100_000)
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, options, tight)
    assert caught.value.code == "media_limit_exceeded" and _left(work) == ["input"]


def test_more_channels_than_a_split_takes(work: Path) -> None:
    source = _input(work, np.zeros((48000, 9)))
    with pytest.raises(MediaRefused) as caught:
        _edit(source, {"start_ms": 100, "end_ms": 500}, output={"channels": "split"})
    assert caught.value.code == "too_many_channels" and _left(work) == ["input"]


def test_the_split_of_a_video_in_lossy_stereo(work: Path) -> None:
    source = work / "input"
    source.write_bytes(media_samples.video(work.parent / "meeting.mp4", secs=3.0).read_bytes())
    done = _edit(source, {"action": "cut", "start_ms": 1000, "end_ms": 1500}, output={"channels": "split"})
    assert [(o.channel, o.format.codec) for o in done.outputs] == [(0, "aac"), (1, "aac")]


def test_a_range_too_short_for_the_format_names_its_length(work: Path) -> None:
    source = _input(work, audio_content.recording())
    with pytest.raises(MediaRefused) as caught:
        _edit(source, {"start_ms": 1000, "end_ms": 1150}, output={"format": {"codec": "opus"}})
    assert caught.value.code == "range_too_short" and "170 ms" in caught.value.detail


def test_a_beep_above_the_band_the_encoder_gets_is_refused(work: Path) -> None:
    """A FLAC of 8 kHz holds 3600 Hz at most; an Opus of 16 kHz takes every beep."""
    source = _input(work, audio_content.recording())
    beep = {"action": "beep", "start_ms": 1000, "end_ms": 2000}
    with pytest.raises(MediaRefused) as caught:
        _edit(source, beep, beep={"frequency_hz": 4000}, output={"format": {"codec": "flac", "sample_rate": 8000}})
    assert caught.value.code == "beep_too_high"
    _edit(source, beep, beep={"frequency_hz": 4000}, output={"format": {"codec": "opus", "sample_rate": 16000}})
