"""The version 1 document the worker writes (``transcript/build.py``), from the pipeline's
segments, chunks and stage records: only what is known, and always valid."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from specivo_speech.pipeline.records import StageRecord
from specivo_speech.stages.types import Chunk, RecognizedChunk, RecSegment, Word
from specivo_speech.transcript import build
from specivo_speech.transcript.v1 import Transcript
from tests.transcript_checks import assert_valid

IDS = [uuid.UUID(int=i) for i in range(1, 4)]

RECORDS = (
    StageRecord("vad", "ok", model="silero-vad", library="faster-whisper 1.2.1", duration_ms=40),
    StageRecord("language_id", "skipped", reason="not_needed"),
    StageRecord("recognition", "ok", model="whisper-large-v3", library="faster-whisper 1.2.1", duration_ms=4200),
    StageRecord("alignment", "ok", model="wav2vec2-align", library="whisperx 3.8.5", duration_ms=300),
    StageRecord("diarization", "ok", model="pyannote", library="pyannote.audio 4.0.4", duration_ms=900),
    StageRecord("punctuation", "ok", reason="in_recognition"),
)


def _run(**given: Any) -> build.Run:
    values: dict[str, Any] = {
        "transcript_id": IDS[0],
        "job_id": IDS[1],
        "file_id": IDS[2],
        "created_at": datetime(2026, 12, 4, 9, 0, tzinfo=UTC),
        "request": {"language": "auto", "word_timings": "preferred", "diarization": {"mode": "preferred"}},
        "word_timings": "preferred",
        "duration_ms": 30000,
        "devices": {"vad": "cpu", "recognition": "cuda", "alignment": "cuda", "diarization": "cuda"},
    }
    return build.Run(**{**values, **given})


def _seg(start: int, end: int, text: str, speaker: str | None = None, **more: Any) -> RecSegment:
    return RecSegment(chunk_index=more.pop("chunk", 0), start_ms=start, end_ms=end, text=text, speaker=speaker, **more)


def _words(*items: tuple[str, int, int]) -> tuple[Word, ...]:
    return tuple(Word(w, s, e, 0.9) for w, s, e in items)


def _doc(*segments: RecSegment, records=RECORDS, warnings=(), chunks=(), recognized=(), **run: Any) -> Transcript:
    output = build.Output(segments, chunks=chunks, recognized=recognized, records=records, warnings=warnings)
    return assert_valid(build.build(_run(**run), output))


EVENING = _words(("Good", 1000, 1400), ("evening.", 1600, 2500))


def test_the_envelope() -> None:
    doc = _doc(_seg(1000, 2500, "Good evening.", "S1", language="en"), client_ref="r1", metadata={"a": 1})
    assert (doc.format, doc.version, doc.id, doc.job_id, doc.complete) == ("speech-transcript", 1, IDS[0], IDS[1], True)
    assert (doc.source.file_id, doc.source.duration_ms, doc.source.timeline.file_id) == (IDS[2], 30000, IDS[2])
    assert (doc.source.timeline.edit_id, doc.source.timeline.derived_from) == (None, None)
    assert (doc.client_ref, doc.metadata) == ("r1", {"a": 1})
    assert doc.request["diarization"] == {"mode": "preferred"}


def test_segments_keep_only_what_is_known() -> None:
    seg = _seg(1000, 2500, "  Good   evening. ", "S1", language="en", words=EVENING, word_source="aligned")
    (out,) = _doc(seg).segments
    assert (out.id, out.start_ms, out.end_ms, out.text, out.speaker, out.language) == (
        0,
        1000,
        2500,
        "Good evening.",
        "S1",
        "en",
    )
    assert (out.confidence, out.text_raw, out.word_timings, out.flags) == (None, None, "aligned", [])
    assert [(w.w, w.start_ms, w.end_ms, w.conf) for w in out.words or []] == [
        ("Good", 1000, 1400, 0.9),
        ("evening.", 1600, 2500, 0.9),
    ]


def test_text_is_nfc_and_a_segment_without_text_is_left_out() -> None:
    doc = _doc(_seg(0, 500, "   "), _seg(600, 900, "café"))
    assert [(s.id, s.text) for s in doc.segments] == [(0, "café")]


def test_times_are_made_valid() -> None:
    words = _words(("late", 2600, 2900), ("early", 900, 1000))
    doc = _doc(_seg(1000, 1000, "early late", words=words, word_source="native"))
    (out,) = doc.segments
    assert (out.start_ms, out.end_ms, out.word_timings) == (1000, 1001, "native")
    assert [(w.w, w.start_ms, w.end_ms) for w in out.words or []] == [("early", 1000, 1000), ("late", 1001, 1001)]


def test_segment_ids_follow_time() -> None:
    doc = _doc(_seg(5000, 6000, "Later."), _seg(0, 1000, "First."), _seg(2000, 3000, "Then."))
    assert [(s.id, s.text) for s in doc.segments] == [(0, "First."), (1, "Then."), (2, "Later.")]


def test_language_per_segment_from_the_segment_or_its_chunk() -> None:
    chunks = (Chunk(0, 0, 5000, language="th"), Chunk(1, 5000, 10000))
    recognized = (RecognizedChunk(1, "en"),)
    doc = _doc(
        _seg(0, 3000, "สวัสดีครับ", chunk=0),
        _seg(5000, 6000, "Hello.", chunk=1),
        _seg(6000, 9000, "ไปกันเลย", language="th", chunk=1),
        chunks=chunks,
        recognized=recognized,
    )
    assert [s.language for s in doc.segments] == ["th", "en", "th"]
    assert [(lang.code, lang.speech_ms, lang.share) for lang in doc.languages] == [
        ("th", 6000, 0.8571),
        ("en", 1000, 0.1429),
    ]


class TestWordTimings:
    def test_requested_off(self) -> None:
        doc = _doc(_seg(0, 1000, "Good evening.", words=EVENING), word_timings="off")
        assert (doc.segments[0].words, doc.segments[0].word_timings) == (None, "not_requested")

    def test_no_words_from_an_aligner_that_ran_is_failed_and_the_stage_partial(self) -> None:
        doc = _doc(_seg(0, 900, "Hm."), _seg(1000, 2500, "Good evening.", words=EVENING, word_source="aligned"))
        assert [s.word_timings for s in doc.segments] == ["failed", "aligned"]
        (alignment,) = [s for s in doc.stages if s.stage == "alignment"]
        assert (alignment.status, alignment.reason, alignment.word_unit) == ("partial", "failed", "word")

    def test_no_aligner_for_the_language_is_unavailable(self) -> None:
        records = (*RECORDS[:3], StageRecord("alignment", "failed", reason="failed"), *RECORDS[4:])
        warning = {"code": "alignment_unavailable", "stage": "alignment", "message": "No aligner for th."}
        doc = _doc(_seg(0, 900, "สวัสดี", language="th"), records=records, warnings=[warning])
        assert doc.segments[0].word_timings == "unavailable"
        (alignment,) = [s for s in doc.stages if s.stage == "alignment"]
        assert (alignment.status, alignment.reason) == ("failed", "alignment_unavailable")
        assert [(w.code, w.segments) for w in doc.warnings] == [("alignment_unavailable", 1)]

    def test_no_aligner_for_one_language_leaves_the_others_failed(self) -> None:
        warning = {"code": "word_timings_unavailable", "stage": "alignment", "language": "th", "message": "No th."}
        doc = _doc(_seg(0, 900, "สวัสดี", language="th"), _seg(1000, 2000, "Hello.", language="en"), warnings=[warning])
        assert [s.word_timings for s in doc.segments] == ["unavailable", "failed"]

    def test_a_failed_stage_names_its_own_failure(self) -> None:
        records = (*RECORDS[:3], StageRecord("alignment", "failed", reason="failed"), *RECORDS[4:])
        warnings = [
            {"code": "word_timings_unavailable", "stage": "alignment", "language": "th", "message": "No th."},
            {"code": "alignment_failed", "stage": "alignment", "message": "The alignment stage failed."},
        ]
        doc = _doc(_seg(0, 900, "Hi."), records=records, warnings=warnings)
        (alignment,) = [s for s in doc.stages if s.stage == "alignment"]
        assert (alignment.status, alignment.reason) == ("failed", "alignment_failed")

    def test_no_aligner_at_all_is_unavailable(self) -> None:
        records = (*RECORDS[:3], StageRecord("alignment", "skipped", reason="unavailable"), *RECORDS[4:])
        doc = _doc(_seg(0, 900, "Hello."), records=records)
        assert doc.segments[0].word_timings == "unavailable"
        (alignment,) = [s for s in doc.stages if s.stage == "alignment"]
        assert (alignment.status, alignment.reason) == ("skipped", "no_model")


class TestStages:
    def test_records_become_stages_with_models_libraries_and_devices(self) -> None:
        doc = _doc(_seg(0, 1000, "Hello.", "S1", words=_words(("Hello.", 0, 900)), word_source="aligned"))
        stages = {s.stage: s for s in doc.stages}
        assert list(stages) == ["vad", "language_id", "recognition", "alignment", "diarization", "punctuation"]
        recognition = stages["recognition"]
        assert (recognition.status, recognition.model, recognition.library) == (
            "ok",
            "whisper-large-v3",
            "faster-whisper 1.2.1",
        )
        assert (recognition.location, recognition.device, recognition.duration_ms) == ("local", "cuda", 4200)
        assert (stages["language_id"].status, stages["language_id"].reason) == ("skipped", "not_needed")
        assert (stages["punctuation"].status, stages["punctuation"].reason) == ("skipped", "native")
        assert stages["punctuation"].device is None and stages["vad"].device == "cpu"

    def test_a_skipped_stage_keeps_only_its_reason(self) -> None:
        records = (*RECORDS[:4], StageRecord("diarization", "skipped", reason="not_requested"), *RECORDS[5:])
        doc = build.build(_run(), build.Output((_seg(0, 1000, "Hello."),), records=records))
        (diarization,) = [s for s in doc["stages"] if s["stage"] == "diarization"]
        assert diarization == {"stage": "diarization", "status": "skipped", "reason": "not_requested"}

    def test_a_stage_left_unfinished(self) -> None:
        records = (*RECORDS[:4], StageRecord("diarization", "pending"), *RECORDS[5:])
        (diarization,) = [s for s in _doc(_seg(0, 1000, "Hi.")).stages if s.stage == "diarization"]
        assert diarization.status == "partial"  # no speaker on the segment
        (pending,) = [s for s in _doc(_seg(0, 1000, "Hi."), records=records).stages if s.stage == "diarization"]
        assert (pending.status, pending.reason) == ("failed", "not_finished")


class TestSpeakers:
    def test_in_order_of_first_speech_with_samples(self) -> None:
        doc = _doc(
            _seg(5000, 21000, "Second.", "S7"),
            _seg(0, 2000, "First.", "S3"),
            _seg(21000, 22000, "Again.", "S7"),
        )
        assert [(s.id, s.label, s.speech_ms, s.segment_count) for s in doc.speakers] == [
            ("S1", "Speaker 1", 2000, 1),
            ("S2", "Speaker 2", 17000, 2),
        ]
        assert [s.speaker for s in doc.segments] == ["S1", "S2", "S2"]
        assert [(r.start_ms, r.end_ms) for r in doc.speakers[1].sample_ranges] == [(5000, 15000), (21000, 22000)]

    def test_overlapping_speech_is_flagged_and_not_a_sample(self) -> None:
        doc = _doc(
            _seg(0, 4000, "One talks.", "S1"), _seg(3000, 6000, "Two talks.", "S2"), _seg(7000, 8000, "Ok.", "S1")
        )
        assert [s.flags for s in doc.segments] == [["overlap"], ["overlap"], []]
        assert [(r.start_ms, r.end_ms) for r in doc.speakers[0].sample_ranges] == [(7000, 8000)]
        assert doc.speakers[1].sample_ranges == []

    def test_diarization_that_labelled_only_some_segments_is_partial(self) -> None:
        doc = _doc(_seg(0, 1000, "One.", "S1"), _seg(1000, 2000, "Two."))
        (diarization,) = [s for s in doc.stages if s.stage == "diarization"]
        assert (diarization.status, diarization.reason) == ("partial", "no_turn")
        assert doc.segments[1].speaker is None


def test_flags_forced_cut_and_low_confidence() -> None:
    chunks = (Chunk(0, 0, 30000, forced_cut=True),)
    doc = _doc(_seg(25000, 30000, "cut here", confidence=0.3), chunks=chunks)
    assert doc.segments[0].flags == ["forced_cut", "low_confidence"]
    assert doc.segments[0].confidence == 0.3


def test_stats_and_an_empty_transcript() -> None:
    doc = _doc(_seg(0, 1500, "Good evening."), _seg(2000, 3000, "Thank you all."))
    assert (doc.stats.segment_count, doc.stats.word_count, doc.stats.speech_ms) == (2, 5, 2500)
    empty = _doc()
    assert (empty.segments, empty.speakers, empty.languages, empty.stats.segment_count) == ([], [], [], 0)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["segments"][0].update(id=3), "id is not its position"),
        (lambda d: d["segments"][1].update(start_ms=500), "not sorted"),
        (lambda d: d["segments"][0].update(end_ms=d["segments"][0]["start_ms"]), "end_ms is not above"),
        (lambda d: d["segments"][0].update(speaker="S9"), "not in speakers"),
        (lambda d: d["segments"][0].update(words=[]), "empty list"),
        (lambda d: d["segments"][0]["words"][0].update(start_ms=0), "inside the segment"),
        (lambda d: d["stats"].update(segment_count=9), "segment_count"),
        (lambda d: d["speakers"].append(dict(d["speakers"][0])), "speaker ids are not unique"),
    ],
)
def test_the_model_refuses_what_the_schema_cannot_state(change, message: str) -> None:
    segments = (
        _seg(1000, 2500, "Good evening.", "S1", words=EVENING, word_source="aligned"),
        _seg(3000, 4000, "Hello.", "S1"),
    )
    document = build.build(_run(), build.Output(segments, records=RECORDS))
    change(document)
    with pytest.raises(ValueError, match=message):
        Transcript.model_validate(document)
