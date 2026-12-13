"""Edits in the media package: options, range rules, the samples, the checks.

Real ffmpeg on small synthetic files; no database. Silenced ranges are measured again
here with ffmpeg's own ``astats`` filter, independent of the service's check.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path

import numpy as np
import pytest

from specivo_speech.core import edits
from specivo_speech.core.edits import Action, InvalidEdit, InvalidRanges, Range
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import edit as media_edit
from specivo_speech.media import edit_audio
from specivo_speech.media.edit import decode_template, edit, encode_template
from specivo_speech.media.edit_audio import Layout, Window
from specivo_speech.media.formats import PCM_INPUT
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.runner import INPUT, OUTPUT
from specivo_speech.media.timeline import Reading
from tests import media_samples

POLICY = MediaPolicy(threads=1)


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *args], check=True, capture_output=True)


def _noise(target: Path, secs: float = 6.0, channels: int = 1, rate: int = 48000, fmt: str = "wav") -> Path:
    """Loud pink noise: every stretch of it is far above -80 dBFS."""
    codec = {"wav": "pcm_s16le", "flac": "flac", "webm": "libopus", "m4a": "aac"}[fmt]
    muxer = {"m4a": "mp4"}.get(fmt, fmt)
    _ffmpeg(
        "-f", "lavfi", "-i", f"anoisesrc=d={secs}:c=pink:r={rate}:a=0.5",
        "-ac", str(channels), "-c:a", codec, "-f", muxer, str(target),
    )  # fmt: skip
    return target


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory.resolve()


def _input(work: Path, made: Path) -> Path:
    target = work / "input"
    target.write_bytes(made.read_bytes())
    return target


def _options(*ranges: dict, **more) -> edits.EditOptions:
    return edits.parse({"operations": list(ranges), **more})


def _peak_dbfs(path: Path, start_ms: int, end_ms: int) -> float:
    """ffmpeg's own measure of a stretch of ``path``: the peak level (dBFS) over every
    channel, from ``astats``. ``-inf`` for digital silence."""
    found = subprocess.run(
        [
            "ffmpeg", "-v", "info", "-nostdin", "-i", str(path),
            "-af", f"atrim=start={start_ms / 1000:.3f}:end={end_ms / 1000:.3f},astats=measure_perchannel=none",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )  # fmt: skip
    levels = re.findall(r"Peak level dB: (-?inf|-?[\d.]+)", found.stderr)
    assert levels, found.stderr[-2000:]
    return max(float(v) for v in levels)


def _duration_ms(path: Path) -> int:
    found = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-of", "json", str(path)], capture_output=True, check=True
    )
    return round(float(json.loads(found.stdout)["format"]["duration"]) * 1000)


# -- options ------------------------------------------------------------------------------------


def test_defaults_are_filled_in() -> None:
    options = _options({"start_ms": 100, "end_ms": 900})
    assert options.ranges == (Range(100, 900, Action.SILENCE),)
    assert (options.pad_ms, options.fade_ms, options.stream, options.delete_source) == (0, 20, 0, False)
    assert (options.beep.frequency_hz, options.beep.level_db) == (1000, -18)
    assert options.output == edits.Output()
    assert options.to_json()["output"] == {"preset": "same", "container": None, "channels": None}
    assert edits.parse(options.to_json()) == options


@pytest.mark.parametrize(
    ("given", "field"),
    [
        ({"operations": []}, "operations"),
        ({"operations": [{"start_ms": 10, "end_ms": 20}] * 1001}, "operations"),
        ({"operations": [{"start_ms": 20, "end_ms": 20}]}, "operations[0].end_ms"),
        ({"operations": [{"start_ms": 30, "end_ms": 20}]}, "operations[0].end_ms"),
        ({"operations": [{"start_ms": -1, "end_ms": 20}]}, "operations[0].start_ms"),
        ({"operations": [{"action": "mute", "start_ms": 0, "end_ms": 20}]}, "operations[0].action"),
        ({"operations": [{"start_ms": 0, "end_ms": 20}], "pad_ms": 2001}, "pad_ms"),
        ({"operations": [{"start_ms": 0, "end_ms": 20}], "fade_ms": 501}, "fade_ms"),
        ({"operations": [{"start_ms": 0, "end_ms": 20}], "beep": {"frequency_hz": 50}}, "beep.frequency_hz"),
        ({"operations": [{"start_ms": 0, "end_ms": 20}], "beep": {"level_db": 0}}, "beep.level_db"),
        ({"operations": [{"start_ms": 0, "end_ms": 20}], "output": "mp3"}, "output.preset"),
        ({"operations": [{"start_ms": 0, "end_ms": 20}], "output": {"preset": "archive", "container": "ogg"}},
         "output.container"),
        ({"operations": [{"start_ms": 0, "end_ms": 20}], "output": {"preset": "recognition", "channels": "keep"}},
         "output.channels"),
    ],
)  # fmt: skip
def test_options_that_break_a_rule_are_refused_by_field(given: dict, field: str) -> None:
    with pytest.raises(InvalidEdit) as caught:
        edits.parse(given)
    assert field in [name for name, _ in caught.value.problems]


def test_overlapping_ranges_of_different_actions_are_refused_in_any_order() -> None:
    with pytest.raises(InvalidRanges) as caught:
        _options(
            {"action": "cut", "start_ms": 5000, "end_ms": 6000},
            {"start_ms": 1000, "end_ms": 2000},
            {"action": "beep", "start_ms": 1900, "end_ms": 2500},
        )
    assert [name for name, _ in caught.value.problems] == ["operations[2]"]
    # Touching is not overlapping; the same action may overlap (it is merged).
    _options({"start_ms": 0, "end_ms": 1000}, {"action": "cut", "start_ms": 1000, "end_ms": 2000})
    _options({"start_ms": 0, "end_ms": 1000}, {"start_ms": 500, "end_ms": 1500})


def test_ranges_are_sorted_merged_clamped_and_padded() -> None:
    given = [
        Range(4000, 4500, Action.CUT),
        Range(1000, 2000),
        Range(1500, 2500),  # merged with the one before
        Range(2600, 3000, Action.BEEP),  # padding meets halfway: 2550
        Range(9000, 12000, Action.CUT),  # clamped at 10000
    ]
    applied = edits.apply(given, 100, 10000)
    assert applied.clamped == 1
    assert applied.ranges == (
        Range(900, 2550, Action.SILENCE),
        Range(2550, 3100, Action.BEEP),
        Range(3900, 4600, Action.CUT),
        Range(8900, 10000, Action.CUT),
    )
    assert edits.total_cut_ms(applied.ranges) == 1800


def test_a_range_that_starts_after_the_end_is_out_of_bounds() -> None:
    with pytest.raises(InvalidRanges) as caught:
        edits.apply([Range(0, 100), Range(5000, 6000)], 0, 5000)
    assert caught.value.problems[0][0] == "operations[1].start_ms"


@pytest.mark.parametrize(
    ("codec", "length", "fails"),
    [("opus", 129, True), ("opus", 130, False), ("aac", 103, True), ("aac", 104, False), ("flac", 1, False)],
)
def test_a_range_must_be_long_enough_to_verify_in_its_codec(codec: str, length: int, fails: bool) -> None:
    assert bool(edits.too_short([Range(1000, 1000 + length)], codec, 20)) is fails


def test_a_beep_is_measured_inside_its_tone_fades() -> None:
    beep = Range(1000, 1500, Action.BEEP)
    assert edits.measured_window(beep, 60, 20) == (1080, 1420)
    assert edits.measured_window(Range(1000, 1500), 60, 20) == (1060, 1440)


@pytest.mark.parametrize(
    ("output", "codec", "container", "preset", "fmt"),
    [
        ("same", "opus", "matroska,webm", "playback", "webm"),
        ("same", "opus", "ogg", "playback", "ogg"),
        ("same", "aac", "mov,mp4,m4a,3gp,3g2,mj2", "playback-aac", None),
        ("same", "mp3", "mp3", "archive", None),
        ("same", None, None, "archive", None),
        ("playback", "aac", "mov", "playback", "webm"),
    ],
)
def test_same_keeps_the_sources_codec_where_it_can(output, codec, container, preset, fmt) -> None:
    chosen = edits.resolve(edits.Output(preset=output), codec, container)
    assert (chosen.preset, chosen.container, chosen.channels) == (preset, fmt, "keep")
    assert edits.resolve(edits.Output(preset="recognition"), "aac", None).channels == "mono"


# -- the commands ------------------------------------------------------------------------------


def test_commands_carry_only_fixed_strings_and_numbers() -> None:
    layout = Layout(48000, 2, 2)
    decode = decode_template(1, layout, 60_500, Reading())
    assert decode[decode.index("-i") + 1] is INPUT and decode[-1] is OUTPUT
    assert ["-map", "0:a:1"] == decode[decode.index("-map") : decode.index("-map") + 2]
    assert ["-f", "s16le"] == decode[-3:-1] and "atrim=duration=60.500" in str(decode[decode.index("-af") + 1])
    fmt = media_edit.plan(_options({"start_ms": 0, "end_ms": 10}, output="playback"), _info("opus")).fmt
    one = decode_template(0, Layout(48000, 1, 2), 60_500, Reading(), channel=1)
    assert str(one[one.index("-af") + 1]).startswith("pan=mono|c0=c1,")
    encode = encode_template(fmt, layout, 1)
    assert encode[:6] == ["-threads", "1", "-f", "s16le", "-ar", "48000"]
    assert ["-application", "voip"] == encode[encode.index("-application") : encode.index("-application") + 2]
    assert all(
        isinstance(a, str) and not a.startswith("/") and "://" not in a for a in encode if a not in (INPUT, OUTPUT)
    )
    assert PCM_INPUT.demuxers == ("s16le", "s32le")
    assert PCM_INPUT.protocols == ("file",)


def _info(codec: str):
    from specivo_speech.media.probe import AudioStream, MediaInfo

    stream = AudioStream(index=0, codec=codec, sample_rate=48000, channels=2, duration_ms=6000)
    return MediaInfo(container="matroska,webm", duration_ms=6000, stream_count=1, audio=(stream,), has_video=False)


# -- the samples -------------------------------------------------------------------------------


def _pcm(tmp_path: Path, frames: int, channels: int = 1, value: int = 10000) -> tuple[Path, Layout]:
    path = tmp_path / "audio.pcm"
    np.full((frames, channels), value, dtype="<i2").tofile(path)
    return path, Layout(1000, channels, 2)  # 1 kHz: one sample per millisecond


def _render(path: Path, layout: Layout, ranges, fade_ms: int = 0) -> np.ndarray:
    fd = edit_audio.adopt(path, 1 << 30, write=True)
    try:
        edit_audio.render(fd, layout, ranges, (edits.Beep(), fade_ms))
    finally:
        edit_audio.os.close(fd)
    return np.fromfile(path, dtype="<i2").reshape(-1, layout.channels)


def test_silence_and_cut_change_exactly_their_samples(tmp_path: Path) -> None:
    path, layout = _pcm(tmp_path, 100, channels=2)
    out = _render(path, layout, [Range(10, 20), Range(50, 70, Action.CUT)])
    assert out.shape == (80, 2)
    assert (out[10:20] == 0).all() and (out[:10] == 10000).all() and (out[20:] == 10000).all()


def test_fades_are_in_the_kept_audio_and_the_range_is_silent_to_its_edges(tmp_path: Path) -> None:
    path, layout = _pcm(tmp_path, 100)
    out = _render(path, layout, [Range(40, 60)], fade_ms=10)[:, 0]
    assert (out[40:60] == 0).all()
    before, after = out[30:40], out[60:70]
    assert list(before) == sorted(before, reverse=True) and before[0] == 9000 and before[-1] == 0 and out[29] == 10000
    assert list(after) == sorted(after) and after[0] == 0 and after[-1] == 9000
    assert (out[:30] == 10000).all() and (out[70:] == 10000).all()


def test_a_fade_takes_at_most_half_of_a_short_kept_stretch(tmp_path: Path) -> None:
    path, layout = _pcm(tmp_path, 100)
    out = _render(path, layout, [Range(10, 20), Range(26, 40, Action.CUT)], fade_ms=10)[:, 0]
    assert len(out) == 86
    assert out[20] == 0 and out[22] > 0  # the 6-sample stretch fades in over 3 and out over 3
    assert out[26] == 0  # after the cut the audio fades back in from 0


def test_a_range_at_the_start_or_end_needs_no_fade_there(tmp_path: Path) -> None:
    path, layout = _pcm(tmp_path, 100)
    out = _render(path, layout, [Range(0, 10), Range(90, 100, Action.CUT)], fade_ms=5)[:, 0]
    assert len(out) == 90 and (out[:10] == 0).all() and out[10] == 0 and out[15] == 10000 and out[84] == 10000


def test_a_beep_is_a_tone_at_its_level(tmp_path: Path) -> None:
    path = tmp_path / "audio.pcm"
    np.full((48000, 1), 20000, dtype="<i2").tofile(path)
    layout = Layout(48000, 1, 2)
    out = _render(path, layout, [Range(200, 800, Action.BEEP)], fade_ms=20)[:, 0].astype(float)
    tone = out[layout.frame(300) : layout.frame(700)]
    assert abs(tone.max() / 32767 - 10 ** (-18 / 20)) < 0.01
    share, _ = edit_audio._tone_share(tone, 1000, 48000)
    assert share > 0.99
    assert abs(out[layout.frame(200)]) < 50  # the tone fades in


def test_adopt_refuses_a_link_and_an_oversized_file(tmp_path: Path) -> None:
    from specivo_speech.media.runner import UnsafeInvocation

    target = tmp_path / "real.pcm"
    target.write_bytes(b"\0" * 64)
    (tmp_path / "link.pcm").symlink_to(target)
    with pytest.raises(UnsafeInvocation):
        edit_audio.adopt(tmp_path / "link.pcm", 1024, write=False)
    with pytest.raises(UnsafeInvocation):
        edit_audio.adopt(target, 32, write=False)
    (tmp_path / "hard.pcm").hardlink_to(target)
    with pytest.raises(UnsafeInvocation):
        edit_audio.adopt(target, 1024, write=False)


def test_measure_finds_sound_in_a_silenced_window(tmp_path: Path) -> None:
    path, layout = _pcm(tmp_path, 100, channels=2, value=0)
    data = np.fromfile(path, dtype="<i2").reshape(-1, 2)
    data[55, 1] = 40  # one sample on the right channel only
    data.tofile(path)
    fd = edit_audio.adopt(path, 1 << 20, write=False)
    try:
        measured = edit_audio.measure(fd, layout, [Window(Action.SILENCE, 50, 60)], edits.Beep())
    finally:
        edit_audio.os.close(fd)
    assert measured.silence_peak == 40
    with pytest.raises(MediaRefused) as caught:
        media_edit.judge(measured, layout, 100)
    assert caught.value.code == "media_check_failed" and "peaks" in caught.value.detail


# -- end to end with ffmpeg ---------------------------------------------------------------------


SILENCES = ({"start_ms": 1000, "end_ms": 1600}, {"start_ms": 0, "end_ms": 400}, {"start_ms": 5500, "end_ms": 6000})


@pytest.mark.parametrize(("output", "lossless"), [("playback", False), ("playback-aac", False), ("archive", True)])
def test_silenced_ranges_measure_silent_with_ffmpeg(work: Path, output: str, lossless: bool) -> None:
    """The done condition: every silenced range of the output, measured by ffmpeg's
    ``astats``, peaks below -80 dBFS (lossy codecs: less the codec's guard at each edge)."""
    source = _input(work, _noise(work.parent / "noise.wav", channels=2))
    done = edit(source, work, _options(*SILENCES, output=output), POLICY)
    assert done.verification["silence_peak_dbfs"] is None or done.verification["silence_peak_dbfs"] <= -80
    guard = edits.GUARD_MS[done.output.format.codec]
    assert (guard == 0) is lossless
    for r in done.applied.ranges:
        peak = _peak_dbfs(done.output.path, r.start_ms + guard, r.end_ms - guard)
        assert peak <= -80, (output, r, peak)
    # ... and the kept audio is still there.
    assert _peak_dbfs(done.output.path, 2000, 5000) > -30
    assert done.output.format.channels == 2  # `same` keeps the channels by default
    assert sorted(p.name for p in work.iterdir() if not p.name.startswith("checked-")) == ["input"]


def test_a_cut_shortens_the_output_by_the_cut_lengths(work: Path) -> None:
    source = _input(work, _noise(work.parent / "noise.wav", secs=8))
    options = _options(
        {"action": "cut", "start_ms": 0, "end_ms": 500},
        {"action": "cut", "start_ms": 3000, "end_ms": 4200},
        {"action": "cut", "start_ms": 7500, "end_ms": 9000},  # clamped at 8000
        {"start_ms": 4200, "end_ms": 5000},
        output="archive",
    )
    done = edit(source, work, options, POLICY)
    assert done.applied.clamped == 1
    assert done.verification["expected_duration_ms"] == 8000 - 500 - 1200 - 500 == 5800
    assert abs(_duration_ms(done.output.path) - 5800) <= edits.CUT_TOLERANCE_MS
    # The silence after the second cut is at 4200 - 1700 = 2500 in the output.
    assert _peak_dbfs(done.output.path, 2500, 3300) == -math.inf
    assert [s["kind"] for s in done.spans] == ["cut", "keep", "cut", "silence", "keep", "cut"]


def test_a_beep_holds_its_tone_in_each_codec(work: Path) -> None:
    source = _input(work, _noise(work.parent / "noise.wav"))
    for output in ("playback", "playback-aac", "archive"):
        options = _options(
            {"action": "beep", "start_ms": 1000, "end_ms": 2000},
            {"action": "beep", "start_ms": 3000, "end_ms": 3400},
            output=output,
            beep={"frequency_hz": 600, "level_db": -12},
        )
        done = edit(source, work, options, POLICY)
        assert done.verification["beep_min_tone_share"] >= edits.BEEP_MIN_TONE_SHARE, output
        done.output.path.unlink()


def test_a_video_and_a_stereo_aac_source_keep_their_codec_with_same(work: Path) -> None:
    source = _input(work, media_samples.video(work.parent / "meeting.mp4", secs=3.0))
    done = edit(source, work, _options({"start_ms": 1000, "end_ms": 1500}), POLICY)
    assert (done.preset, done.output.format.codec, done.output.format.channels) == ("playback-aac", "aac", 2)
    assert abs((done.source.duration_ms or 0) - 3000) < 100  # measured by decoding, not from the header
    assert _peak_dbfs(done.output.path, 1000 + 20, 1500 - 20) <= -80


def test_an_opus_source_stays_opus_in_its_container(work: Path) -> None:
    source = _input(work, _noise(work.parent / "noise.webm", fmt="webm"))
    done = edit(source, work, _options({"action": "cut", "start_ms": 2000, "end_ms": 3000}), POLICY)
    assert (done.preset, done.output.format.extension) == ("playback", "webm")
    assert abs(_duration_ms(done.output.path) - 5000) <= edits.CUT_TOLERANCE_MS


def test_a_range_after_the_end_fails_and_leaves_only_the_input(work: Path) -> None:
    source = _input(work, _noise(work.parent / "noise.wav", secs=2))
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, _options({"start_ms": 2500, "end_ms": 2600}), POLICY)
    assert caught.value.code == "range_out_of_bounds"
    assert sorted(p.name for p in work.iterdir()) == ["input"]


def test_a_range_too_short_for_opus_fails_before_encoding(work: Path) -> None:
    source = _input(work, _noise(work.parent / "noise.wav", secs=2))
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, _options({"start_ms": 500, "end_ms": 600}, output="playback"), POLICY)
    assert caught.value.code == "range_too_short" and "130 ms" in caught.value.detail
    done = edit(source, work, _options({"start_ms": 500, "end_ms": 600}, output="archive"), POLICY)
    assert _peak_dbfs(done.output.path, 500, 600) == -math.inf


def test_a_failed_silence_check_fails_the_edit_and_keeps_nothing(work: Path, monkeypatch) -> None:
    """When the samples were not silenced (a fault), the output's measure catches it."""
    source = _input(work, _noise(work.parent / "noise.wav", secs=2))
    monkeypatch.setattr(edit_audio, "_silence", lambda audio, seg, stop: None)
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, _options({"start_ms": 500, "end_ms": 1500}, output="archive"), POLICY)
    assert caught.value.code == "media_check_failed" and "peaks at" in caught.value.detail
    assert sorted(p.name for p in work.iterdir()) == ["input"]


def test_a_failed_beep_check_fails_the_edit(work: Path, monkeypatch) -> None:
    source = _input(work, _noise(work.parent / "noise.wav", secs=2))
    monkeypatch.setattr(edit_audio, "_tone", lambda audio, seg, effect, layout, stop: None)
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, _options({"action": "beep", "start_ms": 500, "end_ms": 1500}, output="archive"), POLICY)
    assert caught.value.code == "media_check_failed" and "tone" in caught.value.detail


def test_a_wrong_length_fails_the_edit(work: Path, monkeypatch) -> None:
    source = _input(work, _noise(work.parent / "noise.wav", secs=2))
    monkeypatch.setattr(edit_audio, "_compact", lambda audio, kept, stop: len(audio))  # the cut is not made
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, _options({"action": "cut", "start_ms": 500, "end_ms": 1500}, output="archive"), POLICY)
    assert caught.value.code == "media_check_failed" and "expected 1000 ms" in caught.value.detail


def test_a_stream_the_file_lacks_is_refused(work: Path) -> None:
    source = _input(work, _noise(work.parent / "noise.wav", secs=1))
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, _options({"start_ms": 0, "end_ms": 100}, stream=1), POLICY)
    assert caught.value.code == "stream_not_found"


def test_the_encode_reads_raw_pcm_only(work: Path) -> None:
    """The encode's guard refuses any container, so the client's file never reaches it."""
    from specivo_speech.media.runner import Tool, ToolCall, ToolFailed, ToolIO, run_media_tool

    wav = _input(work, _noise(work.parent / "noise.wav", secs=1))
    out = work / "edit-output.flac"
    template = ["-i", INPUT, "-c:a", "flac", "-f", "flac", OUTPUT]
    with pytest.raises(ToolFailed):
        run_media_tool(
            ToolCall(Tool.FFMPEG, template, PCM_INPUT, POLICY.convert_limits(1, 1 << 24)),
            ToolIO(workdir=work, input_path=wav, output_path=out),
        )


def test_a_stored_beep_that_is_not_an_object_is_a_problem_not_a_crash() -> None:
    with pytest.raises(InvalidEdit) as caught:
        edits.parse({"operations": [{"start_ms": 0, "end_ms": 10}], "beep": [1000]})
    assert [name for name, _ in caught.value.problems] == ["beep"]


def test_a_range_to_the_end_takes_the_last_partial_millisecond(tmp_path: Path) -> None:
    path = tmp_path / "audio.pcm"
    np.full((44150, 1), 10000, dtype="<i2").tofile(path)  # 1001.13 ms at 44.1 kHz
    layout = Layout(44100, 1, 2)
    out = _render(path, layout, [Range(900, layout.ms(44150))])[:, 0]
    assert (out[layout.frame(900) :] == 0).all()
    path2 = tmp_path / "cut.pcm"
    np.full((44150, 1), 10000, dtype="<i2").tofile(path2)
    assert len(_render(path2, layout, [Range(900, layout.ms(44150), Action.CUT)])) == layout.frame(900)


def test_a_beep_above_the_outputs_band_is_refused_before_any_work(work: Path) -> None:
    source = _input(work, _noise(work.parent / "phone.wav", secs=1, rate=8000))
    options = _options({"action": "beep", "start_ms": 100, "end_ms": 600}, beep={"frequency_hz": 4000})
    with pytest.raises(MediaRefused) as caught:
        edit(source, work, options, POLICY)
    assert caught.value.code == "beep_too_high"
    assert sorted(p.name for p in work.iterdir()) == ["input"]


def test_the_archive_of_a_sixteen_bit_source_stays_sixteen_bit(work: Path) -> None:
    source = _input(work, _noise(work.parent / "noise.wav", secs=1))
    done = edit(source, work, _options({"start_ms": 100, "end_ms": 300}), POLICY)
    found = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=bits_per_raw_sample", "-of", "csv=p=0",
         str(done.output.path)],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert (done.preset, found.stdout.strip()) == ("archive", "16")


# -- the source's timeline -----------------------------------------------------------------------


def _onset_ms(path: Path) -> float:
    """Where the first sound of ``path`` starts, in milliseconds of its decoded audio."""
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-ac", "1", "-ar", "48000", "-f", "s16le", "-"],
        capture_output=True,
        check=True,
    ).stdout
    samples = np.frombuffer(pcm, dtype="<i2")
    loud = np.flatnonzero(np.abs(samples) > 3000)
    assert loud.size, "no sound decoded"
    return float(loud[0]) * 1000 / 48000


@pytest.mark.parametrize("fmt", ["m4a", "mp3", "ogg"])
def test_encoder_priming_is_trimmed_so_ranges_land_where_the_sound_is(work: Path, fmt: str) -> None:
    """AAC in MP4 (edit list), MP3 (LAME's gapless header) and Opus (pre-skip): ffmpeg drops
    the codec's priming samples, so the decoded audio starts at the source's time 0 and a
    range in milliseconds of the source is exactly where it sounds."""
    source = _input(work, media_samples.click(work.parent / f"click.{fmt}", fmt))
    kept = edit(source, work, _options({"start_ms": 2500, "end_ms": 2600}, output="archive"), POLICY)
    assert abs(_onset_ms(kept.output.path) - media_samples.CLICK_MS) <= 2
    silenced = edit(
        source, work, _options({"start_ms": media_samples.CLICK_MS - 50, "end_ms": 1100}, output="archive"), POLICY
    )
    assert _peak_dbfs(silenced.output.path, media_samples.CLICK_MS - 50, 1100) <= edits.SILENCE_MAX_DBFS
    assert _peak_dbfs(kept.output.path, media_samples.CLICK_MS - 50, 1100) > -6  # the burst was there


def test_an_edit_and_the_recognition_audio_share_the_audio_streams_timeline(work: Path) -> None:
    """A video whose audio starts 500 ms after its picture: the edit, like the recognition
    audio a transcript is timed on, starts at the audio stream's first sample (no shift),
    so ranges taken from a transcript land on the words they came from. A player shows that
    moment 500 ms later (a follow-up moves both to the player's timeline)."""
    from specivo_speech.media.prepare import prepare_recognition

    source = _input(work, media_samples.click(work.parent / "delayed.mp4", "delayed"))
    kept = edit(source, work, _options({"start_ms": 2500, "end_ms": 2600}, output="archive"), POLICY)
    edited_at = _onset_ms(kept.output.path)
    recognition_at = _onset_ms(prepare_recognition(source, work, POLICY).path)
    assert abs(edited_at - recognition_at) <= 2
    assert abs(edited_at - media_samples.CLICK_MS) <= 30  # the AAC priming without an edit list: about 21 ms
