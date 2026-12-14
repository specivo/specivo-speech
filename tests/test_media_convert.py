"""Conversions in the media package: options, formats, commands, checks, time maps.

Real ffmpeg on tiny synthetic files; no database.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from specivo_speech.core import conversions, timemap
from specivo_speech.core.conversions import Channels, InvalidOptions, Preset
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import convert as media_convert
from specivo_speech.media.convert import Expectation, Target, check_output, convert, targets, template
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import AudioStream, MediaInfo
from specivo_speech.media.runner import INPUT, OUTPUT, RunResult
from specivo_speech.media.timeline import Reading
from specivo_speech.media.verify import decoded_ms, parse_progress
from tests import media_samples

POLICY = MediaPolicy(threads=1)
STEREO = AudioStream(index=0, codec="aac", sample_rate=44100, channels=2, duration_ms=2000)


def _probe(path: Path) -> dict:
    found = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        check=True,
    )
    return json.loads(found.stdout)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory.resolve()


def _named_video(work: Path, secs: float) -> Path:
    made = media_samples.video(work.parent / "clip.mp4", secs=secs)
    target = work / "input"
    target.write_bytes(made.read_bytes())
    return target


def _left(work: Path) -> list[str]:
    return sorted(p.name for p in work.iterdir())


# -- options -------------------------------------------------------------------------------


def test_defaults_are_filled_in_per_preset() -> None:
    playback = conversions.parse({"preset": "playback"})
    assert (playback.container, playback.channels, playback.loudness, playback.stream) == ("webm", "mono", "none", 0)
    assert conversions.parse({"preset": "archive"}).channels == Channels.KEEP
    assert conversions.parse({"preset": "playback-aac"}).container is None
    clip = conversions.parse({"preset": "recognition", "start_ms": 500, "end_ms": 1500})
    assert clip.clipped and clip.to_json()["start_ms"] == 500


@pytest.mark.parametrize(
    ("given", "field"),
    [
        ({"preset": "mp3"}, "preset"),
        ({"preset": "archive", "container": "ogg"}, "container"),
        ({"preset": "playback-aac", "container": "webm"}, "container"),
        ({"preset": "playback", "container": "mkv"}, "container"),
        ({"preset": "archive", "loudness": "speech"}, "loudness"),
        ({"preset": "recognition", "loudness": "speech"}, "loudness"),
        ({"preset": "recognition", "channels": "keep"}, "channels"),
        ({"preset": "playback", "channels": "surround"}, "channels"),
        ({"preset": "playback", "start_ms": 1000, "end_ms": 1050}, "end_ms"),
        ({"preset": "playback", "end_ms": 50}, "end_ms"),
        ({"preset": "playback", "stream": -1}, "stream"),
        ({"preset": "playback", "stream": True}, "stream"),
        ({"preset": "playback", "start_ms": "10"}, "start_ms"),
    ],
)
def test_options_that_break_a_rule_are_refused_by_field(given: dict, field: str) -> None:
    with pytest.raises(InvalidOptions) as caught:
        conversions.parse(given)
    assert field in [f for f, _ in caught.value.problems]


# -- formats and the command ----------------------------------------------------------------


def test_each_preset_resolves_to_its_format() -> None:
    def fmt(given: dict, stream: AudioStream = STEREO):
        (target,) = targets(conversions.parse(given), stream)
        return target.format

    playback = fmt({"preset": "playback"})
    assert (playback.codec, playback.encoder, playback.muxer, playback.sample_rate, playback.channels) == (
        "opus",
        "libopus",
        "webm",
        48000,
        1,
    )
    assert playback.bitrate_kbps == 32
    assert fmt({"preset": "playback", "container": "ogg"}).muxer == "ogg"
    assert fmt({"preset": "playback", "channels": "keep"}).bitrate_kbps == 64
    aac = fmt({"preset": "playback-aac"})
    assert (aac.codec, aac.muxer, aac.extension, aac.sample_rate, aac.bitrate_kbps) == ("aac", "mp4", "m4a", 44100, 64)
    assert aac.muxer_options == ("-movflags", "+faststart") and aac.rereads_output
    recognition = fmt({"preset": "recognition"})
    assert (recognition.codec, recognition.sample_rate, recognition.channels, recognition.sample_fmt) == (
        "flac",
        16000,
        1,
        "s16",
    )
    archive = fmt({"preset": "archive"})
    assert (archive.codec, archive.sample_rate, archive.channels) == ("flac", 44100, 2)
    six = AudioStream(index=0, codec="ac3", sample_rate=None, channels=6, duration_ms=None)
    assert (fmt({"preset": "archive"}, six).sample_rate, fmt({"preset": "archive"}, six).channels) == (48000, 6)
    assert fmt({"preset": "playback", "channels": "keep"}, six).channels == 2
    huge = AudioStream(index=0, codec="pcm_s24le", sample_rate=384000, channels=1, duration_ms=None)
    assert fmt({"preset": "archive"}, huge).sample_rate == 192000


def test_split_writes_one_mono_output_per_channel() -> None:
    split = targets(conversions.parse({"preset": "playback", "channels": "split"}), STEREO)
    assert [(t.channel, t.format.channels) for t in split] == [(0, 1), (1, 1)]
    many = AudioStream(index=0, codec="pcm_s16le", sample_rate=8000, channels=9, duration_ms=None)
    with pytest.raises(MediaRefused) as caught:
        targets(conversions.parse({"preset": "archive", "channels": "split"}), many)
    assert caught.value.code == "too_many_channels"
    unknown = AudioStream(index=0, codec="aac", sample_rate=8000, channels=None, duration_ms=None)
    with pytest.raises(MediaRefused):
        targets(conversions.parse({"preset": "archive", "channels": "split"}), unknown)


def test_the_command_is_built_from_fixed_strings_and_numbers_only() -> None:
    options = conversions.parse(
        {"preset": "playback", "channels": "split", "loudness": "speech", "stream": 1, "start_ms": 1500, "end_ms": 4000}
    )
    target = targets(options, STEREO)[1]
    reading = Reading(start_ms=1500, end_ms=4000, seek_ms=1500)
    args = template(options, target, max_secs=3600.0, threads=2, reading=reading)
    assert args[args.index("-ss") + 1] == "1.500" and args.index("-ss") < args.index("-i")
    assert args[args.index("-map") + 1] == "0:a:1"
    chain = str(args[args.index("-af") + 1])
    assert chain == (
        f"pan=mono|c0=c1,{reading.filters(3_601_000)},{media_convert.LOUDNORM},aresample=async=1,atrim=duration=2.500"
    )
    assert chain.count("atrim=duration=2.500") == 2 and "atrim=start=0.000:end=2.520" in chain
    assert args[-1] is OUTPUT and INPUT in args
    for flag in ("-vn", "-sn", "-dn", "-map_metadata", "-map_chapters"):
        assert flag in args
    plain = template(
        conversions.parse({"preset": "archive"}),
        targets(conversions.parse({"preset": "archive"}), STEREO)[0],
        10.0,
        1,
        Reading(),
    )
    assert str(plain[plain.index("-af") + 1]).endswith(
        ",asetpts='min(PTS,STARTPTS+13/TB)',aresample=async=1,atrim=duration=11.000"
    )
    assert "-ss" not in plain and "-t" not in plain


# -- the checks --------------------------------------------------------------------------------


def _out(codec: str = "opus", rate: int = 48000, channels: int = 1, duration: int | None = 2000, streams: int = 1):
    audio = (AudioStream(0, codec, rate, channels, duration),)
    return MediaInfo(
        container="matroska,webm", duration_ms=duration, stream_count=streams, audio=audio, has_video=False
    )


FMT = targets(conversions.parse({"preset": "playback"}), STEREO)[0].format


@pytest.mark.parametrize(
    ("out", "decoded", "expect", "code"),
    [
        (_out(codec="vorbis"), 2000, Expectation(max_ms=10_000, exact_ms=2000), "media_check_failed"),
        (_out(channels=2), 2000, Expectation(max_ms=10_000, exact_ms=2000), "media_check_failed"),
        (_out(rate=44100), 2000, Expectation(max_ms=10_000, exact_ms=2000), "media_check_failed"),
        (_out(streams=2), 2000, Expectation(max_ms=10_000, exact_ms=2000), "media_check_failed"),
        (_out(), 0, Expectation(max_ms=10_000), "media_check_failed"),  # nothing decodes
        (_out(duration=None), 2000, Expectation(max_ms=10_000), "media_check_failed"),
        (_out(), 1000, Expectation(max_ms=10_000), "media_check_failed"),  # truncated: the header claims more
        (_out(duration=1000), 1000, Expectation(max_ms=10_000, exact_ms=2000), "media_check_failed"),
        (_out(duration=900), 900, Expectation(max_ms=10_000, claimed_ms=2000), "media_check_failed"),
        (_out(duration=5000), 5000, Expectation(max_ms=10_000, clip_ms=2000), "media_check_failed"),
        (_out(duration=12_000), 12_000, Expectation(max_ms=10_000), "duration_too_long"),
    ],
)
def test_an_output_that_is_not_what_was_asked_fails(
    out: MediaInfo, decoded: int, expect: Expectation, code: str
) -> None:
    with pytest.raises(MediaRefused) as caught:
        check_output(FMT, out, decoded, expect)
    assert caught.value.code == code


def test_an_output_within_the_tolerance_passes() -> None:
    check_output(FMT, _out(duration=2107), 2100, Expectation(max_ms=10_000, exact_ms=2000))
    check_output(FMT, _out(duration=1200), 1200, Expectation(max_ms=10_000, claimed_ms=2000))


def test_the_decoded_duration_is_the_last_progress_report() -> None:
    report = b"out_time_us=500000\nprogress=continue\nout_time_us=2018604\nout_time=00:00:02.018604\nprogress=end\n"
    assert parse_progress(report) == 2018
    assert parse_progress(b"out_time_us=N/A\nprogress=end\n") == 0
    assert parse_progress(b"") == 0


# -- real conversions ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "codec", "rate", "channels", "container"),
    [
        ({"preset": "playback"}, "opus", 48000, 1, "matroska,webm"),
        ({"preset": "playback", "container": "ogg", "loudness": "speech"}, "opus", 48000, 1, "ogg"),
        ({"preset": "playback-aac"}, "aac", 44100, 1, "mov,mp4,m4a,3gp,3g2,mj2"),
        ({"preset": "recognition"}, "flac", 16000, 1, "flac"),
        ({"preset": "archive"}, "flac", 44100, 2, "flac"),
    ],
)
def test_a_video_becomes_each_preset_and_is_checked(
    work: Path, given: dict, codec: str, rate: int, channels: int, container: str
) -> None:
    source = _named_video(work, 2.0)
    done = convert(source, work, conversions.parse(given), POLICY)
    (out,) = done.outputs
    found = _probe(out.path)
    assert found["format"]["format_name"] == container
    (stream,) = found["streams"]
    assert (stream["codec_name"], int(stream["sample_rate"]), stream["channels"]) == (codec, rate, channels)
    assert abs((out.info.duration_ms or 0) - 2000) < 250
    assert found["format"].get("tags", {}).get("title") is None
    assert done.source.has_video and done.source.duration_ms == out.info.duration_ms


def test_the_aac_copy_has_its_index_at_the_front(work: Path) -> None:
    done = convert(_named_video(work, 1.0), work, conversions.parse({"preset": "playback-aac"}), POLICY)
    data = done.outputs[0].path.read_bytes()
    assert 0 <= data.find(b"moov") < data.find(b"mdat")


def test_split_writes_each_channel_on_its_own(work: Path) -> None:
    done = convert(
        _named_video(work, 1.0), work, conversions.parse({"preset": "recognition", "channels": "split"}), POLICY
    )
    assert [(o.channel, o.info.audio[0].channels) for o in done.outputs] == [(0, 1), (1, 1)]
    assert len({o.path for o in done.outputs}) == 2


def test_a_clip_holds_its_length(work: Path) -> None:
    source = work / "input"
    source.write_bytes(media_samples.tone(work.parent / "t.wav", secs=3).read_bytes())
    done = convert(source, work, conversions.parse({"preset": "playback", "start_ms": 500, "end_ms": 2000}), POLICY)
    assert abs((done.outputs[0].info.duration_ms or 0) - 1500) < 250
    assert done.source.duration_ms == 3000  # the source's own duration stays


def test_a_stream_the_file_lacks_and_a_clip_after_its_end_are_refused(work: Path) -> None:
    source = work / "input"
    source.write_bytes(media_samples.tone(work.parent / "t.wav", secs=1).read_bytes())
    for given, code in (
        ({"preset": "playback", "stream": 1}, "stream_not_found"),
        ({"preset": "playback", "start_ms": 5000}, "clip_out_of_range"),
    ):
        with pytest.raises(MediaRefused) as caught:
            convert(source, work, conversions.parse(given), POLICY)
        assert caught.value.code == code
    assert _left(work) == ["input"]


def _input(work: Path, made: Path) -> Path:
    target = work / "input"
    target.write_bytes(made.read_bytes())
    return target


def test_a_clip_past_the_end_of_an_exact_source_ends_with_it(work: Path) -> None:
    source = _input(work, media_samples.tone(work.parent / "t.wav", secs=1))
    done = convert(source, work, conversions.parse({"preset": "playback", "start_ms": 200, "end_ms": 5000}), POLICY)
    assert abs((done.outputs[0].info.duration_ms or 0) - 800) < 250
    assert done.source_duration_known and done.source.duration_ms == 1000


@pytest.mark.parametrize("sample", ["mp3", "aac"])
def test_an_estimated_duration_is_replaced_by_the_measured_one(work: Path, sample: str) -> None:
    made = (
        media_samples.vbr_mp3(work.parent / "v.mp3")
        if sample == "mp3"
        else media_samples.adts_aac(work.parent / "a.aac")
    )
    done = convert(_input(work, made), work, conversions.parse({"preset": "recognition"}), POLICY)
    assert done.source_duration_known and done.source.duration_ms == done.outputs[0].info.duration_ms
    assert not done.source.duration_estimated


@pytest.mark.parametrize("sample", ["mp3", "video"])
def test_a_clip_of_an_estimated_or_video_source_leaves_its_duration_unknown(work: Path, sample: str) -> None:
    made = (
        media_samples.vbr_mp3(work.parent / "v.mp3") if sample == "mp3" else media_samples.video(work.parent / "c.mp4")
    )
    done = convert(
        _input(work, made), work, conversions.parse({"preset": "playback", "start_ms": 200, "end_ms": 900}), POLICY
    )
    assert not done.source_duration_known  # a header value or a guess: never stored, never mapped
    assert abs((done.outputs[0].info.duration_ms or 0) - 700) < 250


@pytest.mark.parametrize("sample", ["mp3", "video"])
def test_a_clip_after_the_end_of_an_estimated_or_video_source_is_out_of_range(work: Path, sample: str) -> None:
    made = (
        media_samples.vbr_mp3(work.parent / "v.mp3")
        if sample == "mp3"
        else media_samples.video(work.parent / "c.mp4", secs=1)
    )
    with pytest.raises(MediaRefused) as caught:
        convert(_input(work, made), work, conversions.parse({"preset": "playback", "start_ms": 60_000}), POLICY)
    assert caught.value.code == "clip_out_of_range"
    assert _left(work) == ["input"]


def test_keep_mixes_more_than_two_channels_down_to_stereo_for_playback(work: Path) -> None:
    made = work.parent / "quad.wav"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=1",
         "-af", "pan=4.0|c0=c0|c1=c0|c2=c0|c3=c0", "-y", str(made)],
        check=True,
    )  # fmt: skip
    playback = convert(_input(work, made), work, conversions.parse({"preset": "playback", "channels": "keep"}), POLICY)
    assert (playback.outputs[0].info.audio[0].channels, playback.outputs[0].format.bitrate_kbps) == (2, 64)
    for out in playback.outputs:
        out.path.unlink()
    archive = convert(work / "input", work, conversions.parse({"preset": "archive", "channels": "split"}), POLICY)
    assert [(o.channel, o.info.audio[0].channels, o.info.audio[0].codec) for o in archive.outputs] == [
        (0, 1, "flac"), (1, 1, "flac"), (2, 1, "flac"), (3, 1, "flac")
    ]  # fmt: skip


def test_a_tool_killed_from_outside_passes_through_and_leaves_only_the_input(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.media.runner import ToolFailed, ToolResult

    source = _input(work, media_samples.tone(work.parent / "t.wav"))

    def killed(*args, **kwargs):
        (work / "output-0.webm").write_bytes(b"partial")
        raise ToolFailed(RunResult.SIGNAL, ToolResult(returncode=-9, stdout=b"", stderr="", seconds=0.1))

    monkeypatch.setattr(media_convert, "run_media_tool", killed)
    with pytest.raises(ToolFailed) as caught:
        convert(source, work, conversions.parse({"preset": "playback"}), POLICY)
    assert caught.value.reason == "signal"
    assert _left(work) == ["input"]


def test_a_header_that_understates_the_length_cannot_make_the_output_grow(work: Path) -> None:
    """The output is capped by the time budget (here the header's 2 s plus its
    tolerance), not by the deployment's maximum; 8 s of audio behind a 2 s header then
    fail the check against the header instead of writing all 8 s."""
    made = media_samples.claiming_duration(work.parent / "short.mkv", claimed_secs=2, real_secs=8)
    with pytest.raises(MediaRefused) as caught:
        convert(_input(work, made), work, conversions.parse({"preset": "archive"}), POLICY)
    assert caught.value.code == "media_check_failed"
    decoded = int(caught.value.detail.split()[1])
    assert decoded <= 2000 + 210 + 1000 + 50
    assert _left(work) == ["input"]


def test_the_outputs_of_one_job_share_one_allowance(work: Path) -> None:
    from dataclasses import replace

    source = _named_video(work, 1.0)
    small = replace(POLICY, max_output_bytes=40_000)  # one second of FLAC each, not both
    with pytest.raises(MediaRefused) as caught:
        convert(source, work, conversions.parse({"preset": "archive", "channels": "split"}), small)
    assert caught.value.code == "media_limit_exceeded"
    assert _left(work) == ["input"]


def test_outputs_carry_no_encoder_version(work: Path) -> None:
    done = convert(_named_video(work, 1.0), work, conversions.parse({"preset": "playback"}), POLICY)
    import re

    assert not re.search(rb"Lav[fc]\d", done.outputs[0].path.read_bytes())  # "Lavf", never "Lavf61.7.100"


@pytest.mark.parametrize("damage", ["truncate", "replace"])
def test_a_tampered_or_truncated_output_fails_and_leaves_nothing(
    work: Path, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The output is damaged after the tool wrote it: cut to half, or swapped for another
    format. The checks catch it; nothing but the input stays."""
    real = media_convert.take_output

    def damaged(path: Path, target_dir: Path, max_bytes: int) -> Path:
        copy = real(path, target_dir, max_bytes)
        if damage == "truncate":
            data = copy.read_bytes()
            copy.write_bytes(data[: len(data) // 2])
        else:
            copy.write_bytes(media_samples.tone(target_dir / "other.wav", secs=2).read_bytes())
        return copy

    monkeypatch.setattr(media_convert, "take_output", damaged)
    with pytest.raises(MediaRefused) as caught:
        convert(_named_video(work, 2.0), work, conversions.parse({"preset": "playback"}), POLICY)
    assert caught.value.code == "media_check_failed"
    assert _left(work) == ["input"]


def test_hostile_inputs_are_refused_as_before(work: Path) -> None:
    outside = media_samples.tone(work.parent / "outside.wav")
    source = media_samples.hls_playlist(work / "input", outside)
    with pytest.raises(MediaRefused) as caught:
        convert(source, work, conversions.parse({"preset": "playback"}), POLICY)
    assert caught.value.code == "format_not_allowed"
    silent = work / "input"
    silent.write_bytes(media_samples.video_without_audio(work.parent / "silent.mp4").read_bytes())
    with pytest.raises(MediaRefused) as caught:
        convert(silent, work, conversions.parse({"preset": "playback"}), POLICY)
    assert caught.value.code == "no_audio_stream"
    assert _left(work) == ["input"]


# -- time maps ---------------------------------------------------------------------------------


def test_a_whole_conversion_maps_as_the_identity() -> None:
    job, source = uuid.uuid4(), uuid.uuid4()
    mapped = timemap.for_conversion(
        timemap.Ids(job, source), source_duration_ms=2000, output_duration_ms=2010, clip_start_ms=None
    )
    assert mapped["identity"] and mapped["format"] == "speech-time-map" and mapped["version"] == 1
    assert mapped["spans"] == [
        {"kind": "keep", "src_start_ms": 0, "src_end_ms": 2000, "out_start_ms": 0, "out_end_ms": 2000}
    ]


def test_a_clip_maps_with_cuts_before_and_after() -> None:
    mapped = timemap.for_conversion(
        timemap.Ids(uuid.uuid4(), None), source_duration_ms=3000, output_duration_ms=1500, clip_start_ms=500
    )
    assert not mapped["identity"]
    assert [
        (s["kind"], s["src_start_ms"], s["src_end_ms"], s["out_start_ms"], s["out_end_ms"]) for s in mapped["spans"]
    ] == [
        ("cut", 0, 500, 0, 0),
        ("keep", 500, 2000, 0, 1500),
        ("cut", 2000, 3000, 1500, 1500),
    ]
    unknown = timemap.spans_for_clip(0, 1000, None)
    assert unknown == [{"kind": "keep", "src_start_ms": 0, "src_end_ms": 1000, "out_start_ms": 0, "out_end_ms": 1000}]


def test_target_is_hashable_and_presets_are_listed() -> None:
    assert {Target(FMT), Target(FMT)} == {Target(FMT)}
    assert [p.value for p in Preset] == ["playback", "playback-aac", "recognition", "archive"]


# -- the sample clock (usage counts samples, not timestamps) ---------------------------------------


def test_the_decode_check_counts_samples_not_timestamps(work: Path) -> None:
    gapped = _input(work, media_samples.gapped(work.parent / "g.mka", secs=3, gap_secs=2))
    assert _probe(gapped)["format"]["duration"].startswith("5.")  # the timeline claims five seconds
    assert abs(decoded_ms(gapped, POLICY, 10.0) - 3000) <= 25


@pytest.mark.parametrize("fmt", ["matroska", "mpegts"])
@pytest.mark.parametrize("preset", ["playback", "playback-aac", "archive"])
def test_a_gap_in_the_input_becomes_silence_the_output_holds(work: Path, preset: str, fmt: str) -> None:
    """Three seconds of audio over a five-second timeline: every output holds the five
    seconds (the gap as silence) and declares what it holds. Before 0.3.0 a WebM or M4A
    output kept the gap (declared five, held three) and the FLAC presets refused the file."""
    made = media_samples.gapped(work.parent / f"g.{fmt}", secs=3, gap_secs=2, fmt=fmt)
    done = convert(_input(work, made), work, conversions.parse({"preset": preset}), POLICY)
    (out,) = done.outputs
    assert abs((out.info.duration_ms or 0) - 5000) < 250
    assert abs(float(_probe(out.path)["format"]["duration"]) * 1000 - (out.info.duration_ms or 0)) < 250


@pytest.mark.parametrize("preset", ["playback", "playback-aac", "archive"])
def test_a_sample_rate_change_keeps_every_sample(work: Path, preset: str) -> None:
    """ffmpeg rebuilds its filters at the change; the output still holds all five seconds."""
    source = _input(work, media_samples.rate_change(work.parent / "r.mp3"))
    done = convert(source, work, conversions.parse({"preset": preset}), POLICY)
    (out,) = done.outputs
    assert abs((out.info.duration_ms or 0) - 5000) < 250


# -- preset availability ------------------------------------------------------------------------------


def test_a_preset_whose_encoder_the_worker_lacks_is_refused_before_ffmpeg_runs(work: Path) -> None:
    source = _input(work, media_samples.tone(work.parent / "t.wav"))
    flac_only = MediaPolicy(threads=1, encoders=frozenset({"flac"}))
    no_webm = MediaPolicy(threads=1, encoders=frozenset({"flac", "libopus", "-webm"}))
    cases = (("playback", flac_only), ("playback-aac", flac_only), ("playback", no_webm))
    for preset, policy in cases:
        with pytest.raises(MediaRefused) as caught:
            convert(source, work, conversions.parse({"preset": preset}), policy)
        assert caught.value.code == "preset_unavailable"  # not unsupported_input: the file is fine
    assert _left(work) == ["input"]
    assert convert(source, work, conversions.parse({"preset": "archive"}), flac_only).outputs
    assert convert(source, work, conversions.parse({"preset": "playback", "container": "ogg"}), no_webm).outputs


def test_an_unchecked_worker_tries_every_preset(work: Path) -> None:
    MediaPolicy().require_writer("libopus", "webm")  # encoders None: not checked
    with pytest.raises(MediaRefused):
        MediaPolicy(encoders=frozenset()).require_writer("libopus", "webm")


# -- the checks shared with the API -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("media", "stream", "start_ms", "codes"),
    [
        ({"audio_streams": [{}], "duration_ms": 1000, "container": "wav"}, 0, 500, []),
        ({"audio_streams": [{}], "duration_ms": 1000, "container": "wav"}, 1, None, ["stream_not_found"]),
        ({"audio_streams": [{}], "duration_ms": 1000, "container": "wav"}, 0, 1000, ["clip_out_of_range"]),
        (
            {"audio_streams": [{}], "duration_ms": 1000, "container": "wav"},
            2,
            1000,
            ["stream_not_found", "clip_out_of_range"],
        ),
        ({"audio_streams": [{}], "duration_ms": 1000, "container": "mp3"}, 0, 5000, []),  # an estimate: not held
        ({"audio_streams": [{}], "duration_ms": 1000, "has_video": True}, 0, 5000, []),  # a video's header
        (None, 3, 5000, []),  # never probed: the worker decides
    ],
)
def test_the_api_and_the_worker_share_one_source_check(media, stream, start_ms, codes) -> None:
    known = conversions.KnownMedia.of_json(media)
    assert [p.code for p in conversions.source_problems(known, stream, start_ms)] == codes


def test_the_worker_builds_the_same_known_media_from_its_probe() -> None:
    probed = MediaInfo(container="wav", duration_ms=1000, stream_count=1, audio=(STEREO,), has_video=False)
    stored = conversions.KnownMedia.of_json(probed.to_json())
    assert media_convert.known_media(probed) == stored
    estimated = MediaInfo("mp3", 1000, 1, (STEREO,), False, duration_estimated=True)
    assert media_convert.known_media(estimated) == conversions.KnownMedia.of_json(estimated.to_json())
