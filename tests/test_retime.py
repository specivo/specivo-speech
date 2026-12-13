"""``transcript.retime``: every field of a transcript carried onto an edited file's timeline."""

from __future__ import annotations

import json
import traceback
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from specivo_speech.core import timemap
from specivo_speech.core.ids import new_id
from specivo_speech.transcript import v1
from specivo_speech.transcript.retime import Edit, Retimed, RetimeError, read, retime
from tests.transcript_checks import assert_valid

SOURCE = new_id()
OUTPUT = new_id()
SECRET = "Quillfeather"


def _words(*words: tuple[str, int, int]) -> list[dict[str, Any]]:
    return [{"w": w, "start_ms": start, "end_ms": end, "conf": 0.9} for w, start, end in words]


def _segment(start: int, end: int, text: str, words: list | None = None, **fields: Any) -> dict[str, Any]:
    return {
        "start_ms": start,
        "end_ms": end,
        "speaker": None,
        "language": "en",
        "text": text,
        "text_raw": text.lower(),
        "confidence": 0.8,
        "words": words,
        "word_timings": "aligned" if words else "unavailable",
        "flags": [],
        **fields,
    }


def _document(*segments: dict[str, Any], **fields: Any) -> dict[str, Any]:
    ids = list(dict.fromkeys(s["speaker"] for s in segments if s["speaker"]))
    speaker = {"speech_ms": 1, "segment_count": 1, "sample_ranges": [{"start_ms": 0, "end_ms": 1}]}
    return {
        "format": "speech-transcript",
        "version": 1,
        "id": str(new_id()),
        "job_id": str(new_id()),
        "created_at": "2026-12-01T08:00:00Z",
        "complete": True,
        "client_ref": "old-ref",
        "metadata": {"topic": "old"},
        "source": {
            "file_id": str(SOURCE),
            "duration_ms": 10_000,
            "channels": 1,
            "timeline": {"file_id": str(SOURCE), "edit_id": None, "derived_from": None},
        },
        "request": {"language": "en", "tier": "balanced"},
        "languages": [],
        "stages": [],
        "speakers": [{"id": i, "label": f"Speaker {i}", **speaker} for i in ids],
        "segments": [{"id": i, **s} for i, s in enumerate(segments)],
        "warnings": [],
        "stats": {"segment_count": len(segments), "word_count": 0, "speech_ms": 0},
        **fields,
    }


def _run(document: dict[str, Any], *ranges: tuple[str, int, int], source_ms: int = 10_000) -> Retimed:
    ids = timemap.Ids(new_id(), SOURCE, OUTPUT)
    cut = sum(end - start for kind, start, end in ranges if kind == "cut")
    mapped = timemap.for_edit(ids, source_duration_ms=source_ms, output_duration_ms=source_ms - cut, ranges=ranges)
    transcript_id = new_id()
    edit = Edit(transcript_id, ids.job_id, datetime.now(UTC), SOURCE, OUTPUT, mapped, "new-ref", {"topic": "new"})
    old = read(json.dumps(document, ensure_ascii=False).encode())
    before = old.model_copy(deep=True)
    found = retime(old, edit)
    assert old == before  # the old document is never changed
    assert_valid(found.document)
    return found


def _spoken(found: Retimed) -> list[str]:
    return [s["text"] for s in found.document["segments"]]


HELLO = _segment(
    1000, 4000, f"Call {SECRET} now please.",
    _words(("Call", 1000, 1500), (SECRET, 1600, 2400), ("now", 2500, 2800), ("please.", 3000, 4000)),
)  # fmt: skip


# -- words, text and times ------------------------------------------------------------------


@pytest.mark.parametrize("action", ["silence", "beep"])
def test_the_words_of_a_range_go_and_the_times_stay(action: str) -> None:
    found = _run(_document(HELLO), (action, 1600, 2400))
    (segment,) = found.document["segments"]
    assert segment["text"] == "Call now please."
    assert [(w["w"], w["start_ms"], w["end_ms"]) for w in segment["words"]] == [
        ("Call", 1000, 1500), ("now", 2500, 2800), ("please.", 3000, 4000),
    ]  # fmt: skip
    assert (segment["start_ms"], segment["end_ms"], segment["flags"]) == (1000, 4000, ["edited"])
    assert (segment["text_raw"], segment["confidence"], segment["word_timings"]) == (None, None, "aligned")
    assert found.not_trimmed == [] and found.document["warnings"] == []


def test_a_cut_inside_a_segment_moves_what_follows() -> None:
    later = _segment(5000, 6000, "Bye.", _words(("Bye.", 5000, 6000)))
    found = _run(_document(HELLO, later), ("cut", 1550, 2450))
    first, second = found.document["segments"]
    assert (first["start_ms"], first["end_ms"], first["text"]) == (1000, 3100, "Call now please.")
    assert [(w["start_ms"], w["end_ms"]) for w in first["words"]] == [(1000, 1500), (1600, 1900), (2100, 3100)]
    assert (second["id"], second["start_ms"], second["end_ms"]) == (1, 4100, 5100)
    # an untouched segment keeps what it says
    assert (second["text"], second["text_raw"], second["confidence"], second["flags"]) == ("Bye.", "bye.", 0.8, [])


@pytest.mark.parametrize("edge", [(2399, 2600), (2400, 2501), (1499, 1600)])
def test_a_word_across_an_edge_goes_whole(edge: tuple[int, int]) -> None:
    """Any overlap removes the word: a millisecond of it is enough."""
    (text,) = _spoken(_run(_document(HELLO), ("silence", *edge)))
    assert (
        text
        == {
            (2399, 2600): "Call please.",  # the end of one word and the start of the next
            (2400, 2501): f"Call {SECRET} please.",
            (1499, 1600): f"{SECRET} now please.",
        }[edge]
    )


def test_a_range_that_only_meets_a_word_leaves_it() -> None:
    found = _run(_document(HELLO), ("silence", 1500, 1600))
    assert _spoken(found) == [HELLO["text"]]
    (segment,) = found.document["segments"]
    assert (segment["flags"], segment["text_raw"]) == (["edited"], None)  # the range is in the segment


def test_a_word_of_no_length_at_the_edge_goes() -> None:
    words = _words(("Yes", 1000, 1200), (SECRET, 1500, 1500), ("ok.", 1800, 2000))
    document = _document(_segment(1000, 2000, f"Yes {SECRET} ok.", words))
    assert _spoken(_run(document, ("silence", 1500, 1700))) == ["Yes ok."]


def test_a_segment_inside_a_range_or_left_without_words_is_gone() -> None:
    covered = _segment(5000, 6000, f"{SECRET} speaking.")  # no word times
    emptied = _segment(6500, 8000, f"{SECRET}!", _words((f"{SECRET}!", 6600, 7000)))
    found = _run(_document(HELLO, covered, emptied), ("silence", 5000, 7500))
    assert _spoken(found) == [HELLO["text"]]
    assert found.not_trimmed == []


def test_two_ranges_of_different_actions_cover_together() -> None:
    covered = _segment(5000, 6000, f"{SECRET} speaking.")
    found = _run(_document(covered), ("silence", 4900, 5500), ("cut", 5500, 6100))
    assert _spoken(found) == []


def test_everything_removed_is_an_empty_transcript() -> None:
    document = _document({**HELLO, "speaker": "S1"})
    for action in ("silence", "cut"):
        new = _run(document, (action, 0, 10_000)).document
        assert (new["segments"], new["speakers"], new["languages"]) == ([], [], [])
        assert new["stats"] == {"segment_count": 0, "word_count": 0, "speech_ms": 0}


def test_times_past_the_decoded_end_are_clamped_and_belong_to_the_last_range() -> None:
    """A transcript's duration may be some milliseconds longer than the edit's decode."""
    late = _segment(9000, 10_020, "The end.", _words(("The", 9000, 9300), ("end.", 9400, 10_020)))
    assert _run(_document(late)).document["segments"][0]["end_ms"] == 10_000
    past = _segment(10_005, 10_020, SECRET)
    assert _spoken(_run(_document(late, past), ("silence", 9950, 10_000))) == ["The"]


def test_a_text_without_spaces_stays_without_them() -> None:
    thai = _segment(
        0, 3000, "ผมชื่อสมชายครับ",
        _words(("ผม", 0, 400), ("ชื่อ", 400, 900), ("สมชาย", 900, 2000), ("ครับ", 2000, 3000)), language="th",
    )  # fmt: skip
    chinese = _segment(
        4000, 6000, "我叫王小明。", _words(("我", 4000, 4300), ("叫", 4300, 4600), ("王小明。", 4600, 6000)),
        language="zh",
    )  # fmt: skip
    found = _run(_document(thai, chinese), ("silence", 950, 1950), ("cut", 4650, 5900))
    assert _spoken(found) == ["ผมชื่อครับ", "我叫"]


# -- segments whose words cannot be placed -------------------------------------------------------


def test_a_segment_without_word_times_is_kept_whole_and_named() -> None:
    untimed = _segment(1000, 4000, "Anna speaks now.", flags=["forced_cut", "low_confidence"])
    document = _document(_segment(0, 5, "gone"), _segment(10, 800, "Hi.", _words(("Hi.", 10, 800))), untimed)
    found = _run(document, ("cut", 0, 5), ("cut", 2000, 2500))
    kept = found.document["segments"][1]
    assert (kept["text"], kept["words"], kept["word_timings"]) == ("Anna speaks now.", None, "unavailable")
    assert kept["flags"] == ["forced_cut", "edited_range_overlap"]
    assert (kept["text_raw"], kept["confidence"]) == (None, None)
    assert (kept["start_ms"], kept["end_ms"]) == (995, 3495)
    assert found.not_trimmed == [1]  # the id in the new document
    (warning,) = found.document["warnings"]
    assert (warning["code"], warning["segments"], warning["segment_ids"]) == ("text_not_trimmed", 1, [1])
    assert "Anna" not in warning["message"]


def test_words_that_are_not_in_the_text_are_not_trusted() -> None:
    words = _words(("Call", 1000, 1500), ("now", 2500, 2800))
    document = _document(_segment(1000, 2800, "Call Anna now.", words))
    found = _run(document, ("silence", 2600, 2700))
    (segment,) = found.document["segments"]
    assert (segment["text"], segment["words"], segment["word_timings"]) == ("Call Anna now.", None, "failed")
    assert segment["flags"] == ["edited_range_overlap"] and found.not_trimmed == [0]


def test_text_at_no_known_time_counts_as_touched_up_to_the_neighbours() -> None:
    """A segment is as long as its timed words: a text with an untimed word may have been
    said outside it."""
    words = _words(("Call", 3000, 3400), ("now", 3500, 3900))
    document = _document(
        _segment(0, 1000, "Hi.", _words(("Hi.", 0, 1000))),
        _segment(3000, 3900, "Call now Anna", words),
        _segment(6000, 7000, "Bye.", _words(("Bye.", 6000, 7000))),
    )
    assert _run(document, ("silence", 4000, 4500)).not_trimmed == [1]
    assert _run(document, ("silence", 7500, 8000)).not_trimmed == []


# -- an edit of an edit -------------------------------------------------------------------------------


def test_flags_and_the_warning_outlive_another_edit() -> None:
    document = _document(
        {**HELLO, "flags": ["edited"]},
        _segment(5000, 6000, "Anna speaks.", flags=["edited_range_overlap"]),
        _segment(7000, 8000, "Bye.", _words(("Bye.", 7000, 8000))),
    )
    found = _run(document, ("silence", 7100, 7200))
    assert [s["flags"] for s in found.document["segments"]] == [["edited"], ["edited_range_overlap"]]
    assert found.not_trimmed == [1]
    assert [w["code"] for w in found.document["warnings"]] == ["text_not_trimmed"]


# -- everything else in the document --------------------------------------------------------------------


def test_every_other_field_is_computed_anew_or_dropped() -> None:
    document = _document(
        {**_segment(0, 900, f"{SECRET}.", _words((f"{SECRET}.", 0, 900)), language="fr"), "speaker": "S1"},
        {**HELLO, "speaker": "S2"},
        {**_segment(3500, 4500, "Yes.", _words(("Yes.", 3500, 4500))), "speaker": "S3", "flags": ["later_flag"]},
        {**_segment(6000, 9000, "Right.", _words(("Right.", 6000, 9000))), "speaker": "S2", "notes": SECRET},
        languages=[{"code": "fr", "speech_ms": 900, "share": 0.1, "x": SECRET}],
        stages=[
            {
                "stage": "language_id", "status": "ok", "candidates": ["en", "fr"],
                "detected": [{"code": "fr", "share": 0.4}], "diagnostics": SECRET,
            },
            {
                "stage": "alignment", "status": "partial", "reason": "no_model", "model": "aligner",
                "models": {"fr": "aligner-fr", "en": "aligner-en"}, "skipped_languages": ["fr"], "duration_ms": 7,
            },
            {"stage": "recognition", "status": "ok", "reason": f"heard {SECRET}"},
            {"stage": "later_stage", "status": "ok", "model": SECRET},
        ],
        warnings=[
            {"code": "word_timings_unavailable", "stage": "alignment", "message": SECRET, "language": "fr",
             "segments": 1},
            {"code": "alignment_failed", "stage": "alignment", "message": SECRET, "segments": 5, "detail": SECRET},
            {"code": "mixed_language_suspected", "message": SECRET, "languages": ["fr", "en"]},
            {"code": "language_uncertain", "stage": "language_id", "message": SECRET, "language": "en",
             "ranges": [{"start_ms": 0, "end_ms": 900}]},
            {"code": "later_code", "message": SECRET},
        ],
        request={"language": "auto", "tier": "fast", "hint": SECRET},
        diagnostics={"raw": SECRET},
    )  # fmt: skip
    document["speakers"][1] |= {"label": SECRET, "channel": 1, "voice": SECRET}
    document["source"]["title"] = document["source"]["timeline"]["x"] = SECRET
    document["segments"][3]["words"][0]["phonemes"] = SECRET
    found = _run(document, ("silence", 0, 950), ("silence", 1600, 2400))
    new = found.document
    assert SECRET not in json.dumps(new) and "fr" not in {s["language"] for s in new["segments"]}

    assert [s["speaker"] for s in new["segments"]] == ["S1", "S2", "S1"]
    assert [s["flags"] for s in new["segments"]] == [["edited", "overlap"], ["overlap"], []]
    assert new["languages"] == [{"code": "en", "speech_ms": 7000, "share": 1.0}]
    assert new["speakers"] == [
        # the sample: not the edited segment, not the one where two talk
        {"id": "S1", "label": "Speaker 1", "speech_ms": 6000, "segment_count": 2,
         "sample_ranges": [{"start_ms": 6000, "end_ms": 9000}], "channel": 1},
        {"id": "S2", "label": "Speaker 2", "speech_ms": 1000, "segment_count": 1, "sample_ranges": []},
    ]  # fmt: skip
    assert new["stats"] == {"segment_count": 3, "word_count": 5, "speech_ms": 7000}
    assert new["stages"] == [
        {"stage": "language_id", "status": "ok", "candidates": ["en", "fr"]},
        {
            "stage": "alignment", "status": "partial", "model": "aligner", "duration_ms": 7, "reason": "no_model",
            "models": {"en": "aligner-en"},
        },
        {"stage": "recognition", "status": "ok"},
    ]  # fmt: skip
    assert [(w["code"], w.get("segments"), w.get("language")) for w in new["warnings"]] == [
        ("alignment_failed", 0, None),
        ("language_uncertain", None, "en"),
    ]
    assert new["request"] == {"language": "auto", "tier": "fast"}
    assert (new["client_ref"], new["metadata"]) == ("new-ref", {"topic": "new"})
    assert new["source"] == {
        "file_id": str(SOURCE),
        "duration_ms": 10_000,
        "channels": 1,
        "timeline": {"file_id": str(OUTPUT), "edit_id": new["job_id"], "derived_from": document["id"]},
    }
    assert new["id"] != document["id"] and new["job_id"] != document["job_id"]
    assert uuid.UUID(new["id"])


def test_every_field_of_the_format_is_decided_on() -> None:
    """A field added to the format must be given a rule here: it would be dropped in silence."""
    known = {
        v1.Transcript: "format version id job_id created_at complete client_ref metadata source request languages "
        "stages speakers segments warnings stats",
        v1.Source: "file_id duration_ms channels timeline",
        v1.Timeline: "file_id edit_id derived_from",
        v1.LanguageShare: "code speech_ms share",
        v1.DetectedLanguage: "code share",
        v1.Stage: "stage status reason model models library location vendor region device fallback_from "
        "confidence_kind word_unit skipped_languages candidates detected duration_ms",
        v1.Speaker: "id label speech_ms segment_count sample_ranges channel",
        v1.Word: "w start_ms end_ms conf",
        v1.Segment: "id start_ms end_ms speaker language text text_raw confidence words word_timings flags",
        v1.TranscriptWarning: "code stage message language languages segments segment_ids ranges",
        v1.Stats: "segment_count word_count speech_ms",
    }
    for model, fields in known.items():
        assert set(model.model_fields) == set(fields.split()), model.__name__


# -- refusals ---------------------------------------------------------------------------------------------


def test_another_files_transcript_or_a_broken_one_is_refused_without_quoting_it() -> None:
    other = _document(HELLO)
    other["source"]["timeline"]["file_id"] = str(new_id())
    broken = _document(HELLO)
    broken["segments"][0]["speaker"] = SECRET
    for document in (other, broken, {"text": SECRET}):
        with pytest.raises(RetimeError) as caught:
            _run(document, ("silence", 0, 10))
        assert SECRET not in str(caught.value)
        assert SECRET not in "".join(traceback.format_exception(caught.value))
