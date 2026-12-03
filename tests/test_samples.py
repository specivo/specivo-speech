"""Tests for specivo_speech.workers.samples.select_speaker_samples().

Covers segment filtering, threshold relaxation, duration trimming,
spacing enforcement, multi-speaker grouping, and scoring preference.
"""

from __future__ import annotations

import pytest

from specivo_speech.workers.samples import (
    MAX_CLIP_DURATION,
    MAX_SAMPLES,
    MIN_SPACING,
    TRIM_START,
    select_speaker_samples,
)

# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _seg(
    start: float,
    end: float,
    speaker: str = "SPEAKER_00",
    no_speech_prob: float = 0.05,
    avg_logprob: float = -0.3,
) -> dict:
    return {
        "start": start,
        "end": end,
        "text": "test",
        "speaker": speaker,
        "no_speech_prob": no_speech_prob,
        "avg_logprob": avg_logprob,
    }


def _transcript(*segments: dict) -> dict:
    return {"segments": list(segments)}


# ---------------------------------------------------------------------------
# Edge cases — empty / missing data
# ---------------------------------------------------------------------------


class TestEmptyAndNoSpeaker:
    def test_empty_transcript_returns_empty_dict(self):
        result = select_speaker_samples({"segments": []})
        assert result == {}

    def test_missing_segments_key_returns_empty_dict(self):
        result = select_speaker_samples({})
        assert result == {}

    def test_no_speaker_field_returns_empty_dict(self):
        segments = [
            {"start": 0.0, "end": 5.0, "text": "hello", "no_speech_prob": 0.01},
            {"start": 5.0, "end": 10.0, "text": "world", "no_speech_prob": 0.01},
        ]
        result = select_speaker_samples({"segments": segments})
        assert result == {}

    def test_speaker_field_none_returns_empty_dict(self):
        segments = [
            {"start": 0.0, "end": 5.0, "text": "hi", "speaker": None, "no_speech_prob": 0.01},
        ]
        result = select_speaker_samples({"segments": segments})
        assert result == {}


# ---------------------------------------------------------------------------
# Single speaker — basic selection
# ---------------------------------------------------------------------------


class TestSingleSpeaker:
    def test_single_good_segment_is_selected(self):
        result = select_speaker_samples(_transcript(_seg(0.0, 5.0)))
        assert "SPEAKER_00" in result
        assert len(result["SPEAKER_00"]) == 1

    def test_result_structure_is_list_of_tuples(self):
        result = select_speaker_samples(_transcript(_seg(0.0, 5.0)))
        samples = result["SPEAKER_00"]
        assert isinstance(samples, list)
        start, end = samples[0]
        assert isinstance(start, float)
        assert isinstance(end, float)
        assert end > start

    def test_at_most_max_samples_returned(self):
        # 10 segments spaced 60s apart — well beyond MIN_SPACING
        segments = [_seg(i * 60.0, i * 60.0 + 5.0) for i in range(10)]
        result = select_speaker_samples({"segments": segments})
        assert len(result["SPEAKER_00"]) <= MAX_SAMPLES

    def test_multiple_close_segments_merged_and_selected(self):
        # Two segments 0.3s apart (< MERGE_GAP=0.5) → merged into one run
        segs = [_seg(0.0, 3.0), _seg(3.3, 6.0)]
        result = select_speaker_samples({"segments": segs})
        assert "SPEAKER_00" in result
        assert len(result["SPEAKER_00"]) == 1


# ---------------------------------------------------------------------------
# Filtering — short segments and high no_speech_prob
# ---------------------------------------------------------------------------


class TestFiltering:
    def test_short_segments_filtered_out(self):
        # Duration 0.5s < MIN_SEGMENT_DURATION (1.0s)
        result = select_speaker_samples(_transcript(_seg(0.0, 0.5)))
        assert result == {}

    def test_segment_exactly_min_duration_is_kept(self):
        # Duration exactly 1.0s should pass the filter
        result = select_speaker_samples(_transcript(_seg(0.0, 1.0)))
        assert "SPEAKER_00" in result

    def test_high_no_speech_prob_filtered_at_threshold(self):
        # no_speech_prob=0.5 is exactly at threshold — should be included
        result = select_speaker_samples(_transcript(_seg(0.0, 5.0, no_speech_prob=0.5)))
        assert "SPEAKER_00" in result

    def test_no_speech_prob_above_threshold_filtered(self):
        # no_speech_prob=0.51 exceeds default threshold of 0.5
        result = select_speaker_samples(_transcript(_seg(0.0, 5.0, no_speech_prob=0.51)))
        # Should trigger relaxation to 0.7; 0.51 <= 0.7 so it will be included
        assert "SPEAKER_00" in result

    def test_no_speech_prob_above_relaxed_threshold_filtered(self):
        # no_speech_prob=0.75 exceeds even the relaxed threshold of 0.7
        result = select_speaker_samples(_transcript(_seg(0.0, 5.0, no_speech_prob=0.75)))
        assert result == {}

    def test_mix_of_good_and_short_segments(self):
        # Only segments >= 1.0s should contribute
        segs = [
            _seg(0.0, 0.5),  # too short
            _seg(10.0, 15.0),  # good
            _seg(20.0, 20.8),  # too short
        ]
        result = select_speaker_samples({"segments": segs})
        assert "SPEAKER_00" in result
        assert len(result["SPEAKER_00"]) == 1


# ---------------------------------------------------------------------------
# Threshold relaxation
# ---------------------------------------------------------------------------


class TestThresholdRelaxation:
    def test_relaxes_when_fewer_than_3_picks_at_strict_threshold(self):
        # Two segments that pass 0.5 — fewer than 3 → relaxation kicks in.
        # A third segment with no_speech_prob=0.65 (between 0.5 and 0.7) should
        # then be included after relaxation.
        segs = [
            _seg(0.0, 5.0, no_speech_prob=0.05),  # passes 0.5
            _seg(60.0, 65.0, no_speech_prob=0.05),  # passes 0.5
            _seg(120.0, 125.0, no_speech_prob=0.65),  # only passes 0.7
        ]
        result = select_speaker_samples({"segments": segs})
        # After relaxation all three should be included (spacing >= MIN_SPACING)
        assert len(result["SPEAKER_00"]) == 3

    def test_no_relaxation_when_3_or_more_picks_at_strict_threshold(self):
        # Three solid segments — no relaxation needed; noisy one should not appear.
        segs = [
            _seg(0.0, 5.0, no_speech_prob=0.05),
            _seg(60.0, 65.0, no_speech_prob=0.05),
            _seg(120.0, 125.0, no_speech_prob=0.05),
            _seg(180.0, 185.0, no_speech_prob=0.65),  # would only survive relaxation
        ]
        result = select_speaker_samples({"segments": segs})
        # Relaxation check: picks from strict threshold = 3 (or more if spacing ok)
        # The noisy segment at 180s will only appear if relaxation occurred.
        # Since strict threshold gives >= 3, relaxation should NOT happen.
        samples = result["SPEAKER_00"]
        starts = [s for s, _ in samples]
        assert 180.1 not in starts  # TRIM_START applied; 180.0+0.1=180.1


# ---------------------------------------------------------------------------
# Duration trimming
# ---------------------------------------------------------------------------


class TestDurationTrimming:
    def test_trim_start_applied(self):
        result = select_speaker_samples(_transcript(_seg(0.0, 5.0)))
        start, _ = result["SPEAKER_00"][0]
        assert start == pytest.approx(0.0 + TRIM_START, abs=0.001)

    def test_long_clip_capped_at_max_duration(self):
        # 20s segment — should be capped at MAX_CLIP_DURATION after trim
        result = select_speaker_samples(_transcript(_seg(0.0, 20.0)))
        start, end = result["SPEAKER_00"][0]
        assert (end - start) <= MAX_CLIP_DURATION + 0.001

    def test_exact_cap_boundary(self):
        # Segment just over the limit
        result = select_speaker_samples(_transcript(_seg(0.0, MAX_CLIP_DURATION + TRIM_START + 1.0)))
        start, end = result["SPEAKER_00"][0]
        assert end == pytest.approx(start + MAX_CLIP_DURATION, abs=0.001)

    def test_short_clip_not_extended(self):
        # 3s segment should not be padded
        result = select_speaker_samples(_transcript(_seg(10.0, 13.0)))
        start, end = result["SPEAKER_00"][0]
        assert end == pytest.approx(13.0, abs=0.001)
        assert start == pytest.approx(10.0 + TRIM_START, abs=0.001)


# ---------------------------------------------------------------------------
# Spacing enforcement
# ---------------------------------------------------------------------------


class TestSpacingEnforcement:
    def test_nearby_segments_not_both_selected(self):
        # Two segments only 10s apart — well under MIN_SPACING
        segs = [
            _seg(0.0, 5.0),
            _seg(10.0, 15.0),
        ]
        result = select_speaker_samples({"segments": segs})
        assert len(result["SPEAKER_00"]) == 1

    def test_segments_at_min_spacing_both_selected(self):
        # Two segments exactly MIN_SPACING seconds apart
        segs = [
            _seg(0.0, 5.0),
            _seg(MIN_SPACING, MIN_SPACING + 5.0),
        ]
        result = select_speaker_samples({"segments": segs})
        assert len(result["SPEAKER_00"]) == 2

    def test_selected_samples_are_spaced_apart(self):
        # Build many segments, verify all selected pairs respect spacing
        segs = [_seg(i * 60.0, i * 60.0 + 7.0) for i in range(10)]
        result = select_speaker_samples({"segments": segs})
        samples = result["SPEAKER_00"]
        for i, (s1, e1) in enumerate(samples):
            for s2, e2 in samples[i + 1 :]:
                assert abs(s1 - s2) >= MIN_SPACING or abs(e1 - e2) >= MIN_SPACING


# ---------------------------------------------------------------------------
# Multiple speakers
# ---------------------------------------------------------------------------


class TestMultipleSpeakers:
    def test_separate_entries_per_speaker(self):
        segs = [
            _seg(0.0, 5.0, speaker="SPEAKER_00"),
            _seg(60.0, 65.0, speaker="SPEAKER_01"),
        ]
        result = select_speaker_samples({"segments": segs})
        assert "SPEAKER_00" in result
        assert "SPEAKER_01" in result

    def test_speaker_samples_are_independent(self):
        # Both speakers have enough segments; each should have their own picks
        segs = []
        for i in range(3):
            segs.append(_seg(i * 60.0, i * 60.0 + 5.0, speaker="SPEAKER_00"))
            segs.append(_seg(i * 60.0 + 10.0, i * 60.0 + 15.0, speaker="SPEAKER_01"))
        result = select_speaker_samples({"segments": segs})
        assert len(result) == 2
        assert len(result["SPEAKER_00"]) >= 1
        assert len(result["SPEAKER_01"]) >= 1

    def test_speaker_with_no_valid_segments_excluded(self):
        segs = [
            _seg(0.0, 5.0, speaker="SPEAKER_00"),  # good
            _seg(10.0, 10.5, speaker="SPEAKER_01"),  # too short
        ]
        result = select_speaker_samples({"segments": segs})
        assert "SPEAKER_00" in result
        assert "SPEAKER_01" not in result


# ---------------------------------------------------------------------------
# Scoring preference
# ---------------------------------------------------------------------------


class TestScoringPreference:
    def test_ideal_duration_preferred_over_very_short(self):
        # One segment near 7s ideal, one at 1.5s; both pass filters and are spaced.
        # The 7s segment should score higher and appear first when sorted.
        segs = [
            _seg(0.0, 1.5),  # short, lower score
            _seg(100.0, 107.0),  # near ideal 7s, higher score
        ]
        result = select_speaker_samples({"segments": segs})
        samples = result["SPEAKER_00"]
        assert len(samples) == 2
        # First element should be the higher-scored (near-ideal) one
        first_start = samples[0][0]
        assert first_start == pytest.approx(100.0 + TRIM_START, abs=0.001)

    def test_lower_no_speech_prob_preferred(self):
        # Two equally-timed segments; one has much higher no_speech_prob.
        segs = [
            _seg(0.0, 7.0, no_speech_prob=0.4),  # worse — higher no-speech
            _seg(100.0, 107.0, no_speech_prob=0.01),  # better — lower no-speech
        ]
        result = select_speaker_samples({"segments": segs})
        samples = result["SPEAKER_00"]
        first_start = samples[0][0]
        assert first_start == pytest.approx(100.0 + TRIM_START, abs=0.001)

    def test_better_logprob_preferred(self):
        # Two segments of same duration; one has logprob closer to 0 (better).
        segs = [
            _seg(0.0, 7.0, avg_logprob=-0.9),  # worse confidence
            _seg(100.0, 107.0, avg_logprob=-0.1),  # better confidence
        ]
        result = select_speaker_samples({"segments": segs})
        samples = result["SPEAKER_00"]
        first_start = samples[0][0]
        assert first_start == pytest.approx(100.0 + TRIM_START, abs=0.001)
