"""What a conversion's or an edit's outputs are expected to take (``core.output_sizes``)."""

from __future__ import annotations

from typing import Any

import pytest

from specivo_speech.core import conversions, edits, output_sizes
from specivo_speech.core.output_sizes import Source, conversion_bytes, edit_bytes
from specivo_speech.media.convert import targets
from specivo_speech.media.probe import AudioStream

HOUR_MS = 3_600_000
MB = 1_000_000


def _source(
    codec: str = "pcm_s16le", rate: int | None = 48_000, channels: int | None = 2, size: int = 100_000 * MB
) -> Source:
    """An hour; ``size``: by default too large to bound an archive."""
    stream = AudioStream(0, codec, rate, channels, HOUR_MS).to_json()
    media = {"container": "wav", "duration_ms": HOUR_MS, "audio_streams": [stream]}
    return Source(HOUR_MS, size, media)


def _bytes(source: Source, **options: Any) -> float:
    return conversion_bytes(conversions.parse(options), source) / MB


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"preset": "playback"}, 18),  # 32 kbit/s plus a quarter
        ({"preset": "playback", "channels": "keep"}, 36),
        ({"preset": "playback-aac"}, 36),
        ({"preset": "recognition"}, 115.2),  # 16 kHz mono, 16 bits
        ({"preset": "archive"}, 691.2),  # 48 kHz stereo, 16 bits
        ({"preset": "archive", "channels": "mono"}, 345.6),
        ({"preset": "archive", "channels": "split"}, 691.2),
        ({"preset": "playback", "start_ms": 0, "end_ms": HOUR_MS // 2}, 9),
        ({"preset": "playback", "start_ms": HOUR_MS // 2}, 9),
        ({"preset": "playback", "end_ms": 2 * HOUR_MS}, 18),  # past the end
    ],
)
def test_an_hour_of_a_probed_recording(options: dict[str, Any], expected: float) -> None:
    assert _bytes(_source(), **options) == pytest.approx(expected, abs=0.1)


def test_the_archive_follows_the_source() -> None:
    assert _bytes(_source("pcm_alaw", 8000, 1), preset="archive") == pytest.approx(57.6, abs=0.1)
    # decoded lossy audio becomes 24-bit FLAC
    assert _bytes(_source("mp3", 44_100, 2), preset="archive") == pytest.approx(952.6, abs=0.1)
    assert _bytes(_source("flac", 384_000, 1), preset="archive") == _bytes(
        _source("flac", 192_000, 1), preset="archive"
    )


@pytest.mark.parametrize(
    ("codec", "options", "expected"),
    [
        ("flac", {}, 345),
        ("flac", {"channels": "split"}, 690),  # two files, each up to a whole copy
        ("pcm_f32le", {"channels": "split"}, 345),
        ("pcm_alaw", {}, 691.2),  # not lossless once decoded
        ("mp3", {}, 1036.8),
        ("flac", {"preset": "recognition"}, 115.2),
    ],
)
def test_the_archive_of_a_lossless_source_is_about_as_large_as_it(codec: str, options: dict, expected: float) -> None:
    assert _bytes(_source(codec, size=300 * MB), **{"preset": "archive", **options}) == pytest.approx(expected, abs=0.1)


def test_only_a_file_of_unknown_format_is_a_guess() -> None:
    options = conversions.parse({"preset": "playback"})
    assert output_sizes.conversion(options, Source(HOUR_MS, 57 * MB)).guess
    assert not output_sizes.conversion(options, _source()).guess
    assert output_sizes.edit(_edit(), Source(HOUR_MS, 57 * MB)).guess


def test_an_unprobed_file_counts_as_48_khz_stereo_for_its_estimated_length() -> None:
    unprobed = Source(HOUR_MS, 57 * MB)
    assert _bytes(unprobed, preset="archive") == pytest.approx(691.2, abs=0.1)
    assert _bytes(unprobed, preset="playback") == pytest.approx(18, abs=0.1)


@pytest.mark.parametrize("media", [None, {}, {"audio_streams": None}, {"audio_streams": ["x"]}, {"audio_streams": []}])
def test_a_malformed_probe_counts_as_none(media: Any) -> None:
    assert conversion_bytes(conversions.parse({"preset": "archive"}), Source(1000, 1, media)) > 0


def test_nothing_known_still_reserves_something() -> None:
    assert conversion_bytes(conversions.parse({"preset": "playback"}), Source(None)) > 0


@pytest.mark.parametrize("preset", list(conversions.Preset))
@pytest.mark.parametrize("channels", ["mono", "keep", "split"])
@pytest.mark.parametrize("source", [1, 2, 6])
def test_the_estimate_counts_the_outputs_the_worker_writes(preset: str, channels: str, source: int) -> None:
    """Never below the target rate of the formats ``media.convert`` picks, nor above the
    size it lets a tool write."""
    try:
        options = conversions.parse({"preset": preset, "channels": channels})
    except conversions.InvalidOptions:
        pytest.skip("not a valid combination")
    stream = AudioStream(0, "pcm_s16le", 48_000, source, HOUR_MS)
    formats = [target.format for target in targets(options, stream)]
    estimate = conversion_bytes(options, _source(channels=source))
    least = sum((f.bitrate_kbps or 0) * 125 * 3600 for f in formats)
    if formats[0].codec == "flac":
        least = sum(f.sample_rate * f.channels * 2 * 3600 for f in formats)
    assert least <= estimate <= sum(f.max_output_bytes(3600) for f in formats)


def _edit(**output: Any) -> edits.EditOptions:
    operations = [{"action": "cut", "start_ms": 0, "end_ms": 1000}]
    return edits.parse({"operations": operations, **({"output": output} if output else {})})


def test_an_edit_that_keeps_the_format() -> None:
    assert edit_bytes(_edit(), Source(HOUR_MS, 57 * MB)) / MB == pytest.approx(57, abs=0.1)  # as its source
    assert edit_bytes(_edit(), _source("opus")) / MB == pytest.approx(36, abs=0.1)
    assert edit_bytes(_edit(), _source("pcm_s16le")) / MB == pytest.approx(691.2, abs=0.1)


def test_an_edit_to_a_preset() -> None:
    assert edit_bytes(_edit(preset="recognition"), Source(HOUR_MS, 57 * MB)) / MB == pytest.approx(115.2, abs=0.1)
