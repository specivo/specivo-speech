"""Tests for specivo_speech.transcript.builder module.

Tests JSON builder, quality scores, speaker stats, datetime parsing,
and JSON-to-markdown roundtrip.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from specivo_speech.transcript.builder import (
    build_transcript_json,
    compute_quality_scores,
    compute_speaker_stats,
    json_to_markdown,
    normalize_word,
    parse_recording_datetime,
    to_v1,
    without_words,
)

# ---------------------------------------------------------------------------
# parse_recording_datetime
# ---------------------------------------------------------------------------


class TestParseRecordingDatetime:
    def test_compact_pattern(self):
        dt = parse_recording_datetime("20260801040304.m4a")
        assert dt == datetime(2026, 8, 1, 4, 3, 4)

    def test_embedded_pattern(self):
        dt = parse_recording_datetime("recording_20260801040304_xyz.mp3")
        assert dt == datetime(2026, 8, 1, 4, 3, 4)

    def test_no_match(self):
        assert parse_recording_datetime("lesson_05.mp3") is None

    def test_invalid_date(self):
        # Month 99 is invalid
        assert parse_recording_datetime("20269901010101.m4a") is None


# ---------------------------------------------------------------------------
# compute_quality_scores
# ---------------------------------------------------------------------------


class TestComputeQualityScores:
    def test_empty_segments(self):
        scores = compute_quality_scores([])
        assert scores["mean_logprob"] is None
        assert scores["mean_no_speech_prob"] is None
        assert scores["high_nospeech_ratio"] is None
        assert scores["words_per_minute"] is None

    def test_with_known_segments(self):
        segments = [
            {
                "start": 0.0,
                "end": 5.0,
                "text": "สวัสดี hello",
                "avg_logprob": -0.3,
                "no_speech_prob": 0.02,
                "compression_ratio": 1.5,
                "words": [
                    {"word": "สวัสดี", "score": 0.95},
                    {"word": "hello", "score": 0.90},
                ],
            },
            {
                "start": 5.0,
                "end": 10.0,
                "text": "ทดสอบ test",
                "avg_logprob": -0.4,
                "no_speech_prob": 0.05,
                "compression_ratio": 1.3,
                "words": [
                    {"word": "ทดสอบ", "score": 0.80},
                    {"word": "test", "score": 0.30},
                ],
            },
        ]
        scores = compute_quality_scores(segments)
        assert scores["mean_logprob"] == pytest.approx(-0.35, abs=0.01)
        assert scores["mean_no_speech_prob"] == pytest.approx(0.035, abs=0.01)
        assert scores["mean_compression_ratio"] == pytest.approx(1.4, abs=0.01)
        # 1 out of 4 words below 0.5 threshold
        assert scores["low_confidence_ratio"] == pytest.approx(0.25, abs=0.01)
        # No segments with no_speech_prob > 0.6
        assert scores["high_nospeech_ratio"] == pytest.approx(0.0, abs=0.01)
        assert scores["words_per_minute"] is not None
        assert scores["thai_script_ratio"] is not None
        assert scores["thai_script_ratio"] > 0

    def test_high_nospeech_ratio(self):
        """Segments with high no_speech_prob should be counted."""
        segments = [
            {"start": 0, "end": 5, "text": "hello", "no_speech_prob": 0.9},
            {"start": 5, "end": 10, "text": "world", "no_speech_prob": 0.7},
            {"start": 10, "end": 15, "text": "test", "no_speech_prob": 0.1},
        ]
        scores = compute_quality_scores(segments)
        # 2 out of 3 segments above 0.6
        assert scores["high_nospeech_ratio"] == pytest.approx(2 / 3, abs=0.01)

    def test_no_whisperx_fields(self):
        """Segments without avg_logprob etc. should yield None for those."""
        segments = [{"start": 0, "end": 5, "text": "hello world"}]
        scores = compute_quality_scores(segments)
        assert scores["mean_logprob"] is None
        assert scores["low_confidence_ratio"] is None


# ---------------------------------------------------------------------------
# compute_speaker_stats
# ---------------------------------------------------------------------------


class TestComputeSpeakerStats:
    def test_multi_speaker(self):
        segments = [
            {"start": 0, "end": 5, "text": "Hello there", "speaker": "SPEAKER_00"},
            {"start": 5, "end": 8, "text": "Hi back", "speaker": "SPEAKER_01"},
            {"start": 8, "end": 12, "text": "How are you doing today", "speaker": "SPEAKER_00"},
        ]
        stats = compute_speaker_stats(segments)
        assert stats["count"] == 2
        assert "SPEAKER_00" in stats["speakers"]
        assert "SPEAKER_01" in stats["speakers"]

        s0 = stats["speakers"]["SPEAKER_00"]
        assert s0["turn_count"] == 2
        assert s0["duration_secs"] == pytest.approx(9.0, abs=0.1)
        assert s0["word_count"] == 7  # "Hello there" + "How are you doing today"

        s1 = stats["speakers"]["SPEAKER_01"]
        assert s1["turn_count"] == 1
        assert s1["word_count"] == 2

    def test_no_speakers(self):
        segments = [{"start": 0, "end": 5, "text": "No speaker"}]
        stats = compute_speaker_stats(segments)
        assert stats["count"] == 0
        assert stats["speakers"] == {}


# ---------------------------------------------------------------------------
# build_transcript_json
# ---------------------------------------------------------------------------


class TestBuildTranscriptJson:
    def _make_raw(self, segments=None, words=None, duration=60.0):
        return {
            "result": {
                "segments": segments
                or [
                    {
                        "start": 0.5,
                        "end": 3.2,
                        "text": "สวัสดีค่ะ",
                        "speaker": "SPEAKER_00",
                        "avg_logprob": -0.28,
                        "no_speech_prob": 0.01,
                        "compression_ratio": 1.4,
                        "words": [
                            {"word": "สวัสดี", "start": 0.5, "end": 0.9, "speaker": "SPEAKER_00", "score": 0.95},
                            {"word": "ค่ะ", "start": 0.9, "end": 1.2, "speaker": "SPEAKER_00", "score": 0.92},
                        ],
                    },
                ],
            },
            "detected_language": "th",
            "model_name": "large-v3",
            "duration_secs": duration,
        }

    def test_basic_structure(self):
        raw = self._make_raw()
        result = build_transcript_json(
            raw=raw,
            file_id="test-uuid",
            original_name="lesson.mp3",
            queue_name="thai-lessons",
            language="th",
            dual_lang=None,
            no_diarize=False,
            device="cuda",
            transcribe_secs=5.0,
            compute_type="float16",
        )
        assert result["v"] == 2
        assert result["meta"]["file_id"] == "test-uuid"
        assert result["meta"]["original_name"] == "lesson.mp3"
        assert result["meta"]["queue_name"] == "thai-lessons"
        assert result["meta"]["content_source"] == "thai-lessons"
        assert result["meta"]["model_name"] == "large-v3"
        assert result["meta"]["device"] == "cuda"
        assert result["meta"]["compute_type"] == "float16"
        assert result["meta"]["detected_language"] == "th"
        assert result["meta"]["languages_requested"] == ["th"]
        assert result["meta"]["dual_lang"] is None
        assert result["meta"]["no_diarize"] is False
        assert result["meta"]["aligned"] is True  # segments have words
        assert result["meta"]["diarized"] is True  # segments have speaker + no_diarize=False
        assert result["meta"]["segment_count"] == 1
        assert result["meta"]["word_count"] == 1  # "สวัสดีค่ะ" is 1 word
        assert len(result["segments"]) == 1
        seg = result["segments"][0]
        assert seg["text"] == "สวัสดีค่ะ"
        assert seg["speaker"] == "SPEAKER_00"
        assert seg["word_count"] == 1
        assert seg["avg_logprob"] == -0.28
        assert seg["no_speech_prob"] == 0.01
        assert seg["compression_ratio"] == 1.4
        # v2: words nested in their segment, no top-level list
        assert "words" not in result
        assert seg["text_raw"] is None
        assert seg["words"] == [
            {"w": "สวัสดี", "start": 0.5, "end": 0.9, "conf": 0.95},
            {"w": "ค่ะ", "start": 0.9, "end": 1.2, "conf": 0.92},
        ]
        assert result["meta"]["word_timestamps"] is True

    def test_words_kept_for_long_files(self):
        raw = self._make_raw(duration=3600.0)
        result = build_transcript_json(
            raw=raw,
            file_id="test-uuid",
            original_name="long.mp3",
            queue_name="q",
            language="th",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=120.0,
        )
        # v1 dropped words over 30 minutes; v2 keeps them for any length
        assert len(result["segments"][0]["words"]) == 2

    def test_dual_lang(self):
        raw = self._make_raw()
        raw["dual_lang"] = ("th", "en")
        result = build_transcript_json(
            raw=raw,
            file_id="test-uuid",
            original_name="lesson.mp3",
            queue_name="q",
            language="th",
            dual_lang="th,en",
            no_diarize=False,
            device="cuda",
            transcribe_secs=5.0,
        )
        assert result["meta"]["dual_lang"] == "th,en"
        assert result["meta"]["languages_requested"] == ["th", "en"]

    def test_recording_datetime_from_filename(self):
        raw = self._make_raw()
        result = build_transcript_json(
            raw=raw,
            file_id="test-uuid",
            original_name="20260801040304.m4a",
            queue_name="q",
            language="th",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=5.0,
        )
        assert result["meta"]["recording_datetime"] == "2026-08-01T04:03:04"

    def test_recording_datetime_explicit(self):
        raw = self._make_raw()
        result = build_transcript_json(
            raw=raw,
            file_id="test-uuid",
            original_name="lesson.mp3",
            queue_name="q",
            language="th",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=5.0,
            recording_datetime="2026-03-01T14:30:00",
        )
        assert result["meta"]["recording_datetime"] == "2026-03-01T14:30:00"

    def test_aligned_false_without_words(self):
        """Segments without word-level data → aligned=False."""
        raw = self._make_raw(
            segments=[
                {"start": 0, "end": 5, "text": "hello world", "speaker": "SPEAKER_00"},
            ]
        )
        result = build_transcript_json(
            raw=raw,
            file_id="id",
            original_name="f.mp3",
            queue_name="q",
            language="en",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=1.0,
        )
        assert result["meta"]["aligned"] is False
        assert result["meta"]["diarized"] is True

    def test_diarized_false_when_no_diarize(self):
        """Even with speaker labels, diarized=False when no_diarize=True."""
        raw = self._make_raw()
        result = build_transcript_json(
            raw=raw,
            file_id="id",
            original_name="f.mp3",
            queue_name="q",
            language="th",
            dual_lang=None,
            no_diarize=True,
            device="cpu",
            transcribe_secs=1.0,
        )
        assert result["meta"]["diarized"] is False

    def test_diarized_false_without_speakers(self):
        """Segments without speaker → diarized=False."""
        raw = self._make_raw(
            segments=[
                {"start": 0, "end": 5, "text": "no speaker"},
            ]
        )
        result = build_transcript_json(
            raw=raw,
            file_id="id",
            original_name="f.mp3",
            queue_name="q",
            language="en",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=1.0,
        )
        assert result["meta"]["diarized"] is False

    def test_temperature_on_segments(self):
        """Temperature field preserved when present in raw segments."""
        raw = self._make_raw(
            segments=[
                {"start": 0, "end": 5, "text": "hello", "temperature": 0.0},
            ]
        )
        result = build_transcript_json(
            raw=raw,
            file_id="id",
            original_name="f.mp3",
            queue_name="q",
            language="en",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=1.0,
        )
        assert result["segments"][0]["temperature"] == 0.0

    def test_temperature_absent_when_not_in_raw(self):
        """Temperature field omitted when not in raw segments."""
        raw = self._make_raw(
            segments=[
                {"start": 0, "end": 5, "text": "hello"},
            ]
        )
        result = build_transcript_json(
            raw=raw,
            file_id="id",
            original_name="f.mp3",
            queue_name="q",
            language="en",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=1.0,
        )
        assert "temperature" not in result["segments"][0]

    def test_compute_type_none_by_default(self):
        raw = self._make_raw()
        result = build_transcript_json(
            raw=raw,
            file_id="id",
            original_name="f.mp3",
            queue_name="q",
            language="th",
            dual_lang=None,
            no_diarize=False,
            device="cpu",
            transcribe_secs=1.0,
        )
        assert result["meta"]["compute_type"] is None


# ---------------------------------------------------------------------------
# json_to_markdown
# ---------------------------------------------------------------------------


class TestJsonToMarkdown:
    def test_with_speakers(self):
        transcript = {
            "v": 1,
            "meta": {
                "original_name": "lesson.mp3",
                "duration_secs": 60.0,
                "detected_language": "th",
                "dual_lang": None,
                "transcribed_at": "2026-03-01T14:30:00Z",
                "model_name": "large-v3",
                "no_diarize": False,
                "speaker_stats": {"count": 2, "speakers": {}},
            },
            "segments": [
                {"text": "สวัสดีค่ะ", "speaker": "SPEAKER_00"},
                {"text": "สบายดีไหม", "speaker": "SPEAKER_00"},
                {"text": "สบายดี", "speaker": "SPEAKER_01"},
            ],
        }
        md = json_to_markdown(transcript)
        assert "# lesson" in md
        assert "[SPEAKER_00]" in md
        assert "[SPEAKER_01]" in md
        assert "สวัสดีค่ะ สบายดีไหม" in md
        assert "สบายดี" in md
        assert "pyannote speaker diarization" in md

    def test_without_speakers(self):
        transcript = {
            "v": 1,
            "meta": {
                "original_name": "lecture.mp3",
                "duration_secs": 120.0,
                "detected_language": "en",
                "dual_lang": None,
                "transcribed_at": "2026-03-01T14:30:00Z",
                "model_name": "large-v3",
                "no_diarize": True,
                "speaker_stats": {"count": 0, "speakers": {}},
            },
            "segments": [
                {"text": "Hello everyone"},
                {"text": "Welcome to the lecture"},
            ],
        }
        md = json_to_markdown(transcript)
        assert "# lecture" in md
        assert "[SPEAKER" not in md
        assert "Hello everyone Welcome to the lecture" in md
        assert "pyannote" not in md

    def test_dual_lang(self):
        transcript = {
            "v": 1,
            "meta": {
                "original_name": "lesson.mp3",
                "duration_secs": 60.0,
                "detected_language": "th",
                "dual_lang": "th,en",
                "transcribed_at": "2026-03-01T14:30:00Z",
                "model_name": "large-v3",
                "no_diarize": False,
                "speaker_stats": {"count": 1, "speakers": {}},
            },
            "segments": [
                {"text": "สวัสดี", "speaker": "SPEAKER_00"},
                {"text": "Hello", "speaker": "SPEAKER_00"},
            ],
        }
        md = json_to_markdown(transcript)
        assert "**Language:** th+en" in md
        assert "dual-language mode: th+en" in md


# ---------------------------------------------------------------------------
# Format version 2 helpers
# ---------------------------------------------------------------------------


def _v2_transcript():
    raw = {
        "result": {
            "segments": [
                {
                    "start": 1.0,
                    "end": 2.5,
                    "text": "Good evening.",
                    "text_raw": "good evening",
                    "words": [
                        {"w": "Good", "start": 1.0, "end": 1.4, "conf": None},
                        {"w": "evening.", "start": 1.6, "end": 2.5, "conf": None},
                    ],
                },
                {
                    "start": 3.0,
                    "end": 4.0,
                    "text": "Begin.",
                    "text_raw": "begin",
                    "words": [{"w": "Begin.", "start": 3.0, "end": 4.0, "conf": None}],
                },
            ]
        },
        "detected_language": "en",
        "model_name": "gigaam-v4_ctc",
        "duration_secs": 4000.0,
    }
    return build_transcript_json(
        raw=raw,
        file_id="f",
        original_name="talk.mp3",
        queue_name="q",
        language="en",
        dual_lang=None,
        no_diarize=True,
        device="cpu",
        transcribe_secs=1.0,
        model_id="gigaam-v4-ctc",
        diarize_method="none",
    )


class TestFormatV2:
    def test_gigaam_segments_keep_text_raw_and_words(self):
        t = _v2_transcript()
        seg = t["segments"][0]
        assert seg["text"] == "Good evening."
        assert seg["text_raw"] == "good evening"
        assert seg["speaker"] is None
        assert [w["w"] for w in seg["words"]] == ["Good", "evening."]
        assert t["meta"]["punctuation"] is True
        assert t["meta"]["word_timestamps"] is True
        assert t["meta"]["model_id"] == "gigaam-v4-ctc"

    def test_segment_without_words_has_null_words(self):
        raw = {
            "result": {"segments": [{"start": 0, "end": 1, "text": "hi"}]},
            "detected_language": "en",
            "model_name": "small",
            "duration_secs": 1.0,
        }
        t = build_transcript_json(
            raw=raw,
            file_id="f",
            original_name="a.mp3",
            queue_name=None,
            language="en",
            dual_lang=None,
            no_diarize=True,
            device="cpu",
            transcribe_secs=0.1,
        )
        assert t["segments"][0]["words"] is None
        assert t["meta"]["word_timestamps"] is False

    def test_unaligned_whisper_word_keeps_null_times(self):
        assert normalize_word({"word": " 1990"}) == {"w": "1990", "start": None, "end": None, "conf": None}

    def test_to_v1_builds_top_level_words_with_segment_ids(self):
        v1 = to_v1(_v2_transcript())
        assert v1["v"] == 1
        assert "words" not in v1["segments"][0] and "text_raw" not in v1["segments"][0]
        assert [w["word"] for w in v1["words"]] == ["Good", "evening.", "Begin."]
        assert [w["segment_id"] for w in v1["words"]] == [0, 0, 1]
        assert "word_timestamps" not in v1["meta"]

    def test_to_v1_leaves_v1_alone(self):
        old = {"v": 1, "meta": {}, "segments": [], "words": None}
        assert to_v1(old) is old

    def test_without_words(self):
        t = without_words(_v2_transcript())
        assert all("words" not in s for s in t["segments"])
        assert t["segments"][0]["text_raw"] == "good evening"

    def test_markdown_names_gigaam(self):
        assert "Transcribed with GigaAM" in json_to_markdown(_v2_transcript())
