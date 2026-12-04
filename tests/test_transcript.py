"""The version 1 document the worker writes (``transcript/assemble.py``): only what is known."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from specivo_speech.transcript.assemble import Run, assemble, ms
from specivo_speech.transcript.v1 import Transcript

IDS = [uuid.UUID(int=i) for i in range(1, 4)]


def _run(**given: Any) -> Run:
    values: dict[str, Any] = {
        "transcript_id": IDS[0],
        "job_id": IDS[1],
        "file_id": IDS[2],
        "created_at": datetime(2026, 12, 4, 9, 0, tzinfo=UTC),
        "request": {"language": "auto", "word_timings": "preferred", "diarization": {"mode": "preferred"}},
        "model_id": "whisper-large-v3",
        "engine": "whisperx",
        "device": "cuda",
        "duration_ms": 30000,
        "transcribe_ms": 4200,
        "word_timings": "preferred",
        "word_timings_supported": True,
        "diarization": "preferred",
        "diarize_method": "pyannote",
    }
    return Run(**{**values, **given})


def _seg(start: float, end: float, text: str, speaker: str | None = None, words: list | None = None) -> dict:
    seg: dict[str, Any] = {"start": start, "end": end, "text": text, "avg_logprob": -0.2}
    if speaker:
        seg["speaker"] = speaker
    if words is not None:
        seg["words"] = words
    return seg


def _raw(*segments: dict, language: str | None = "en") -> dict:
    return {"result": {"segments": list(segments)}, "detected_language": language}


def _doc(raw: dict, **run: Any) -> Transcript:
    document = assemble(raw, _run(**run))
    return Transcript.model_validate(document)  # every document is a valid version 1 transcript


WORDS = [
    {"word": "Good", "start": 1.0, "end": 1.4, "score": 0.91},
    {"word": "evening.", "start": 1.6, "end": 2.5, "score": 1.3},
]


def test_ms_rounds_and_never_goes_negative() -> None:
    assert (ms(1.2345), ms(None), ms(-0.5)) == (1234, 0, 0)


def test_the_envelope() -> None:
    doc = _doc(_raw(_seg(1.0, 2.5, " Good evening.", "SPEAKER_00", WORDS)), client_ref="r1", metadata={"a": 1})
    assert (doc.format, doc.version, doc.id, doc.job_id, doc.complete) == ("speech-transcript", 1, IDS[0], IDS[1], True)
    assert (doc.source.file_id, doc.source.duration_ms, doc.source.timeline.file_id) == (IDS[2], 30000, IDS[2])
    assert (doc.client_ref, doc.metadata) == ("r1", {"a": 1})
    assert doc.request["diarization"] == {"mode": "preferred"}


def test_segments_keep_only_what_is_known() -> None:
    doc = _doc(_raw(_seg(1.0, 2.5, "  Good   evening. ", "SPEAKER_00", WORDS)))
    (seg,) = doc.segments
    assert (seg.id, seg.start_ms, seg.end_ms, seg.text, seg.speaker, seg.language) == (
        0,
        1000,
        2500,
        "Good evening.",
        "S1",
        "en",
    )
    assert seg.confidence is None  # log probabilities are not a confidence
    assert seg.word_timings == "aligned"
    assert seg.words is not None
    assert [(w.w, w.start_ms, w.end_ms, w.conf) for w in seg.words] == [
        ("Good", 1000, 1400, 0.91),
        ("evening.", 1600, 2500, 1.0),
    ]


def test_unaligned_words_are_left_out_and_a_segment_without_any_failed() -> None:
    words = [{"word": "Hm", "start": None, "end": None}]
    doc = _doc(_raw(_seg(0.0, 1.0, "Hm", words=words), _seg(1.0, 2.0, "Good evening.", words=WORDS)))
    assert (doc.segments[0].words, doc.segments[0].word_timings) == (None, "failed")
    assert [s.stage for s in doc.stages] == ["recognition", "alignment", "diarization"]
    alignment = doc.stages[1]
    assert (alignment.status, alignment.library) == ("partial", "whisperx")


def test_gigaam_times_words_natively_without_an_alignment_stage() -> None:
    doc = _doc(
        _raw(_seg(0.0, 1.0, "hello", words=[{"w": "hello", "start": 0.1, "end": 0.9, "conf": 0.8}]), language="ru"),
        engine="gigaam",
        model_id="gigaam-v4-ctc",
        diarization="off",
        diarize_method="none",
    )
    assert doc.segments[0].word_timings == "native"
    assert [s.stage for s in doc.stages] == ["recognition", "diarization"]
    assert (doc.stages[1].status, doc.stages[1].reason) == ("skipped", "not_requested")


def test_word_timings_off_or_unsupported() -> None:
    off = _doc(_raw(_seg(0.0, 1.0, "Good evening.", words=WORDS)), word_timings="off")
    assert (off.segments[0].words, off.segments[0].word_timings) == (None, "not_requested")
    assert (off.stages[1].status, off.stages[1].reason) == ("skipped", "not_requested")
    unsupported = _doc(_raw(_seg(0.0, 1.0, "Good evening.")), word_timings_supported=False)
    assert unsupported.segments[0].word_timings == "unavailable"
    assert unsupported.stages[1].reason == "unavailable"


def test_speakers_in_order_of_first_speech() -> None:
    doc = _doc(
        _raw(
            _seg(5.0, 9.0, "Second.", "SPEAKER_01"),
            _seg(0.0, 2.0, "First.", "SPEAKER_00"),
            _seg(9.0, 10.0, "Again.", "SPEAKER_01"),
        )
    )
    assert [(s.id, s.label, s.speech_ms, s.segment_count) for s in doc.speakers] == [
        ("S1", "Speaker 1", 2000, 1),
        ("S2", "Speaker 2", 5000, 2),
    ]
    assert [(r.start_ms, r.end_ms) for r in doc.speakers[1].sample_ranges] == [(5000, 9000), (9000, 10000)]
    assert doc.stages[-1].status == "ok"


def test_diarization_that_labelled_only_some_segments_is_partial() -> None:
    doc = _doc(_raw(_seg(0.0, 1.0, "One.", "SPEAKER_00"), _seg(1.0, 2.0, "Two.")))
    assert (doc.stages[-1].status, doc.segments[1].speaker) == ("partial", None)


def test_diarization_off_lists_no_speakers() -> None:
    doc = _doc(_raw(_seg(0.0, 1.0, "One.")), diarization="off", diarize_method="none")
    assert doc.speakers == [] and doc.segments[0].speaker is None
    assert (doc.stages[-1].status, doc.stages[-1].reason) == ("skipped", "not_requested")


def test_engine_labels_without_a_diarization_are_dropped() -> None:
    doc = _doc(_raw(_seg(0.0, 1.0, "One.", "SPEAKER_00")), diarization="off", diarize_method="none")
    assert doc.speakers == [] and doc.segments[0].speaker is None


def test_segment_ids_follow_time() -> None:
    doc = _doc(_raw(_seg(5.0, 6.0, "Later."), _seg(0.0, 1.0, "First."), _seg(2.0, 3.0, "Then.")))
    assert [(s.id, s.text) for s in doc.segments] == [(0, "First."), (1, "Then."), (2, "Later.")]


def test_languages_and_stats() -> None:
    doc = _doc(_raw(_seg(0.0, 1.5, "Good evening."), _seg(2.0, 3.0, "Thank you all.")))
    assert [(lang.code, lang.speech_ms, lang.share) for lang in doc.languages] == [("en", 2500, 1.0)]
    assert (doc.stats.segment_count, doc.stats.word_count, doc.stats.speech_ms) == (2, 5, 2500)
    unknown = _doc(_raw(_seg(0.0, 1.0, "x"), language="auto"))
    assert unknown.languages == [] and unknown.segments[0].language is None


def test_warnings_are_carried() -> None:
    warning = {"code": "diarization_unavailable", "stage": "diarization", "message": "No diarization here."}
    doc = _doc(_raw(), warnings=[warning], diarize_method="none")
    assert [w.code for w in doc.warnings] == ["diarization_unavailable"]
    assert doc.segments == [] and doc.stats.segment_count == 0


def test_a_thai_transcript() -> None:
    doc = _doc(_raw(_seg(0.0, 2.0, "สวัสดีครับ"), language="th"), model_id="whisper-th-large-v3")
    assert (doc.segments[0].text, doc.segments[0].language) == ("สวัสดีครับ", "th")
