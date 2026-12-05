"""The published JSON Schema of the transcript format (``schemas/speech-transcript-1.json``)
and the stored form of a document (zstd JSON)."""

from __future__ import annotations

import copy
import io
import json
from typing import Any

import pytest

from specivo_speech.transcript import schema, storage
from tests.transcript_checks import assert_valid, validator

# The example of the format's design page: a two-speaker call in Thai and English.
SAMPLE: dict[str, Any] = {
    "format": "speech-transcript",
    "version": 1,
    "id": "0193b2f4-8d3a-7c21-9a55-3f0c6e1d2a10",
    "job_id": "0193b2f1-02aa-7e0f-b1c4-77d2a9f0c3e8",
    "created_at": "2026-12-03T09:14:22Z",
    "complete": True,
    "client_ref": "upload-4821",
    "metadata": {"purpose": "weekly sync"},
    "source": {
        "file_id": "0193b2f0-5b11-7aa0-8f3e-1c9d4b7a6e52",
        "duration_ms": 1824300,
        "channels": 1,
        "timeline": {"file_id": "0193b2f0-5b11-7aa0-8f3e-1c9d4b7a6e52", "edit_id": None, "derived_from": None},
    },
    "request": {"language": "auto", "language_candidates": ["th", "en"], "word_timings": "preferred"},
    "languages": [
        {"code": "th", "speech_ms": 1210000, "share": 0.74},
        {"code": "en", "speech_ms": 425000, "share": 0.26},
    ],
    "stages": [
        {"stage": "prepare", "status": "ok", "tool": "ffmpeg 7.1", "duration_ms": 3900},
        {"stage": "vad", "status": "ok", "model": "silero-vad-v5", "location": "local", "device": "cpu"},
        {
            "stage": "recognition",
            "status": "ok",
            "location": "local",
            "device": "cuda",
            "models": {"th": "whisper-th-large-v3-combined", "en": "whisper-large-v3"},
            "library": "faster-whisper 1.2.1",
            "confidence_kind": "avg_token_probability",
        },
        {
            "stage": "alignment",
            "status": "partial",
            "models": {"en": "wav2vec2-base-960h-en"},
            "skipped_languages": ["th"],
            "reason": "no_model",
            "word_unit": "word",
        },
        {"stage": "punctuation", "status": "skipped", "reason": "native"},
    ],
    "speakers": [
        {"id": "S1", "label": "Speaker 1", "speech_ms": 980000, "segment_count": 1, "sample_ranges": []},
        {"id": "S2", "label": "Speaker 2", "speech_ms": 655000, "segment_count": 1, "sample_ranges": []},
    ],
    "segments": [
        {
            "id": 0,
            "start_ms": 15200,
            "end_ms": 19840,
            "speaker": "S1",
            "language": "th",
            "text": "สวัสดีครับ เริ่มประชุมกันเลยนะครับ",
            "text_raw": None,
            "confidence": 0.93,
            "words": None,
            "word_timings": "unavailable",
            "flags": [],
        },
        {
            "id": 1,
            "start_ms": 20310,
            "end_ms": 23900,
            "speaker": "S2",
            "language": "en",
            "text": "Sure, let us start with the release plan.",
            "text_raw": None,
            "confidence": 0.96,
            "words": [
                {"w": "Sure,", "start_ms": 20310, "end_ms": 20640, "conf": 0.98},
                {"w": "let", "start_ms": 20700, "end_ms": 20830, "conf": 0.97},
            ],
            "word_timings": "aligned",
            "flags": [],
        },
    ],
    "warnings": [
        {
            "code": "word_timings_unavailable",
            "stage": "alignment",
            "language": "th",
            "segments": 1,
            "message": "No alignment model is installed for th; these segments have no word timings.",
        }
    ],
    "stats": {"segment_count": 2, "word_count": 11, "speech_ms": 8220},
}


def test_the_checked_in_schema_is_current() -> None:
    assert schema.main(["--check"]) == 0, "run `make transcript-schema`"


def test_the_design_example_is_valid() -> None:
    document = assert_valid(copy.deepcopy(SAMPLE))
    assert [s.stage for s in document.stages][-1] == "punctuation"


def test_the_schema_is_open_for_added_fields_and_values() -> None:
    later = copy.deepcopy(SAMPLE)
    later["summary"] = {"added": "in a later minor release"}
    later["segments"][0]["flags"] = ["music"]
    later["warnings"][0]["code"] = "a_later_code"
    later["stages"].append({"stage": "translation", "status": "ok"})
    assert_valid(later)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.pop("format"),
        lambda d: d.update(version=2),
        lambda d: d["segments"][0].update(start_ms=1.5),
        lambda d: d["segments"][0].pop("word_timings"),
        lambda d: d["segments"][0].update(word_timings="guessed"),
        lambda d: d["stages"][0].update(status="done"),
        lambda d: d["segments"][1]["words"][0].update(conf=1.5),
    ],
)
def test_the_schema_refuses(change) -> None:
    broken = copy.deepcopy(SAMPLE)
    change(broken)
    assert list(validator().iter_errors(broken))


def test_the_old_services_format_is_not_version_1() -> None:
    old = {"v": 2, "meta": {"detected_language": "en"}, "segments": [{"id": 0, "start": 0.0, "end": 1.0, "text": "Hi"}]}
    assert list(validator().iter_errors(old))


class TestStorage:
    def test_round_trip_and_the_json_size(self) -> None:
        encoded = storage.encode(SAMPLE)
        raw = storage.canonical_json(SAMPLE)
        assert encoded.json_bytes == len(raw) and encoded.content[:4] == b"\x28\xb5\x2f\xfd"  # zstd frame
        assert storage.decode(encoded.content) == SAMPLE
        assert "สวัสดี".encode() in raw  # UTF-8, not escaped
        with storage.json_reader(io.BytesIO(encoded.content)) as stream:
            assert json.loads(stream.read()) == SAMPLE

    def test_a_document_too_large_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(storage, "MAX_JSON_BYTES", 100)
        with pytest.raises(storage.DocumentTooLarge):
            storage.decode(storage.encode(SAMPLE).content)
