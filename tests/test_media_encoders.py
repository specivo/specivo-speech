"""The preset encoders a media worker checks at its start (``ffmpeg -encoders``), and
the build queries the runner allows without an input. Real ffmpeg; no database."""

from __future__ import annotations

from specivo_speech.core import conversions
from specivo_speech.media import encoders, tool_version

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


def test_the_listing_gives_the_preset_encoders_it_holds() -> None:
    assert encoders.parse(LISTING) == {"aac", "flac"}
    assert encoders.parse(b"") == frozenset()
    assert encoders.parse(b"A....D flac   before the rule: a header line\n") == frozenset()


def test_the_installed_ffmpeg_is_asked_through_the_runner() -> None:
    found = encoders.available()
    assert "flac" in found and found <= conversions.ENCODERS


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


def test_each_preset_writes_with_the_encoder_the_check_looks_for() -> None:
    from specivo_speech.media.convert import targets
    from specivo_speech.media.probe import AudioStream

    stream = AudioStream(index=0, codec="aac", sample_rate=44100, channels=2, duration_ms=1000)
    for preset in conversions.Preset:
        (target,) = targets(conversions.parse({"preset": str(preset)}), stream)
        assert target.format.encoder == conversions.PRESET_ENCODERS[preset]
