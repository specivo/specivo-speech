"""The encoders and muxers of the presets that a media worker checks at its start, and
the build queries the runner allows without an input. Real ffmpeg; no database."""

from __future__ import annotations

from pathlib import Path

import pytest

from specivo_speech.core import conversions
from specivo_speech.core.conversions import Availability, Container, Preset
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import encoders, tool_version
from specivo_speech.media.policy import MediaPolicy

LISTING = b"""Encoders:
 V..... = Video
 A..... = Audio
 ------
 V....D a64multi             Multicolor charset for Commodore 64 (codec a64_multi)
 A....D aac                  AAC (Advanced Audio Coding)
 A....D flac                 FLAC (Free Lossless Audio Codec)
 A..X.D opus                 Opus
 V....D libopus              not audio: never counted
"""

MUXERS = b"""Formats:
 D.. = Demuxing supported
 .E. = Muxing supported
 ..d = Is a device
 ---
  E  flac            raw FLAC
  E  ipod,mp4        MP4 under two names
 D   ogg             read, not written
  E  matroska        Matroska
"""


def test_the_listing_gives_the_preset_encoders_it_holds() -> None:
    assert encoders.parse(LISTING) == {"aac", "flac"}
    assert encoders.parse(b"") == frozenset()
    assert encoders.parse(b"A....D flac   before the rule: a header line\n") == frozenset()


def test_the_muxers_are_the_formats_it_writes() -> None:
    assert encoders.parse_muxers(MUXERS) == {"flac", "mp4"}
    assert encoders.parse_muxers(b"") == frozenset()


def test_the_installed_ffmpeg_is_asked_through_the_runner(tmp_path: Path) -> None:
    found = encoders.available(tmp_path)
    assert "flac" in found and "-flac" not in found
    assert conversions.TAKES_FORMATS in found
    known = conversions.ENCODERS | {conversions.no_muxer(m) for m in conversions.MUXERS}
    assert found - {conversions.TAKES_FORMATS} <= known


def test_a_muxer_it_lacks_is_in_the_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo_speech.media import runner

    def build(call: runner.ToolCall, io: runner.ToolIO) -> runner.ToolResult:
        return runner.ToolResult(0, {"-encoders": LISTING, "-muxers": MUXERS}[str(call.args[0])], "", 0.1)

    monkeypatch.setattr(runner, "run_media_tool", build)
    assert encoders.available(tmp_path) == {
        "aac", "flac", "-webm", "-ogg", "-wav", "-mp3", conversions.TAKES_FORMATS,
    }  # fmt: skip


def test_doctor_reads_the_ffmpeg_version_through_the_runner() -> None:
    """``-version`` reads no file: it runs without the one ``-i`` a template needs."""
    version = tool_version.ffmpeg_version()
    assert version is None or version >= (4, 0)


def test_a_preset_is_available_only_when_every_checked_worker_has_its_encoder() -> None:
    status = conversions.availability([["flac", "aac", "libopus"], ["flac", "aac"], None])
    assert status[conversions.Preset.PLAYBACK] == conversions.Availability.UNAVAILABLE
    assert status[conversions.Preset.PLAYBACK_AAC] == conversions.Availability.AVAILABLE
    assert status[conversions.Preset.ARCHIVE] == conversions.Availability.AVAILABLE
    unknown = conversions.availability([None])
    assert set(unknown.values()) == {conversions.Availability.UNKNOWN}  # nobody checked: jobs wait
    assert set(conversions.availability([]).values()) == {conversions.Availability.UNKNOWN}


def test_a_missing_muxer_makes_only_what_needs_it_unavailable() -> None:
    everything = ["aac", "flac", "libopus"]
    for lacking, preset in (("webm", Preset.PLAYBACK), ("mp4", Preset.PLAYBACK_AAC)):
        status = conversions.availability([everything, [*everything, conversions.no_muxer(lacking)]])
        assert [p for p in Preset if status[p] == Availability.UNAVAILABLE] == [preset]
    no_flac = conversions.availability([[*everything, "-flac"]])
    assert no_flac[Preset.RECOGNITION] == no_flac[Preset.ARCHIVE] == Availability.UNAVAILABLE
    no_webm = [[*everything, "-webm"]]
    assert conversions.available(no_webm, Preset.PLAYBACK, Container.OGG) == Availability.AVAILABLE
    assert conversions.available([[*everything, "-ogg"]], Preset.PLAYBACK) == Availability.AVAILABLE


def test_a_list_from_before_muxers_were_checked_hides_no_preset() -> None:
    before = conversions.availability([["aac", "flac", "libopus"]])
    assert set(before.values()) == {Availability.AVAILABLE}


def test_the_worker_refuses_what_it_cannot_write() -> None:
    policy = MediaPolicy(encoders=frozenset({"libopus", "-webm"}))
    policy.require_writer("libopus", "ogg")
    MediaPolicy().require_writer("libopus", "webm")  # not checked
    for encoder, muxer in (("libopus", "webm"), ("aac", "mp4")):
        with pytest.raises(MediaRefused) as caught:
            policy.require_writer(encoder, muxer)
        assert caught.value.code == "preset_unavailable"


def test_each_preset_writes_with_what_the_check_looks_for() -> None:
    from specivo_speech.media.convert import targets
    from specivo_speech.media.probe import AudioStream

    stream = AudioStream(index=0, codec="aac", sample_rate=44100, channels=2, duration_ms=1000)
    asked = [(preset, None) for preset in Preset] + [(Preset.PLAYBACK, container) for container in Container]
    for preset, container in asked:
        given = {"preset": str(preset), "container": str(container) if container else None}
        (target,) = targets(conversions.parse(given), stream)
        assert target.format.encoder == conversions.PRESET_ENCODERS[preset]
        assert target.format.muxer == conversions.muxer_of(preset, container) and target.format.muxer in encoders.MUXERS
