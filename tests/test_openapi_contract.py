"""The checked-in /v1 OpenAPI document: up to date, valid, and complete in its conventions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from openapi_spec_validator import validate
from pydantic import ValidationError

from specivo_speech.api.v1 import openapi
from specivo_speech.api.v1.schemas.transcriptions import TranscriptionRequest
from specivo_speech.transcript.v1 import Transcript

DOCUMENT = Path(__file__).resolve().parents[1] / openapi.DOCUMENT


@pytest.fixture(scope="module")
def doc() -> dict:
    return json.loads(DOCUMENT.read_text(encoding="utf-8"))


def _operations(doc: dict):
    for path, operations in doc["paths"].items():
        for method, operation in operations.items():
            yield method.upper(), path, operation


def test_the_checked_in_document_is_current():
    assert DOCUMENT.read_text(encoding="utf-8") == openapi.render(openapi.build()), "run `make openapi`"


def test_the_document_is_valid_openapi_3_1(doc):
    assert doc["openapi"].startswith("3.1")
    validate(doc)


def test_every_v1_operation_names_its_scope(doc):
    for method, path, operation in _operations(doc):
        if path.startswith("/v1/") or path == "/metrics":
            scope = operation["x-required-scope"]
            assert operation["security"] == [{openapi.SCHEME: [scope]}], (method, path)
        else:
            assert operation["security"] == [], (method, path)


def test_every_error_status_uses_the_one_error_body(doc):
    for method, path, operation in _operations(doc):
        for status, response in operation["responses"].items():
            if int(status) >= 400:
                schema = response["content"]["application/json"]["schema"]
                assert schema == {"$ref": "#/components/schemas/ErrorBody"}, (method, path, status)
    assert "HTTPValidationError" not in json.dumps(doc)


def test_every_response_carries_a_request_id_and_limits_carry_retry_after(doc):
    for method, path, operation in _operations(doc):
        assert {"$ref": "#/components/parameters/XRequestId"} in operation["parameters"], (method, path)
        for status, response in operation["responses"].items():
            assert "X-Request-Id" in response["headers"], (method, path, status)
            if status in ("429", "503"):
                assert "Retry-After" in response["headers"], (method, path, status)


def test_creates_take_an_idempotency_key(doc):
    creates = {(m, p) for m, p, op in _operations(doc) if op.get("x-idempotent-create")}
    assert creates == {("POST", "/v1/files"), ("POST", "/v1/transcriptions"), ("POST", "/v1/conversions"),
                       ("POST", "/v1/edits")}  # fmt: skip
    for method, path, operation in _operations(doc):
        if (method, path) in creates:
            names = {p.get("name") for p in operation["parameters"]}
            assert "Idempotency-Key" in names


def _refs(node, found: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref", "")
        if ref.startswith("#/components/schemas/"):
            found.add(ref.rsplit("/", 1)[-1])
        for value in node.values():
            _refs(value, found)
    elif isinstance(node, list):
        for value in node:
            _refs(value, found)


def _reachable(doc: dict, roots: set[str]) -> set[str]:
    seen: set[str] = set()
    todo = set(roots)
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        found: set[str] = set()
        _refs(doc["components"]["schemas"][name], found)
        todo |= found - seen
    return seen


def _response_schemas(doc: dict) -> set[str]:
    roots: set[str] = set()
    for _, _, operation in _operations(doc):
        _refs(operation["responses"], roots)
    return _reachable(doc, roots)


def test_no_response_schema_is_closed(doc):
    """Responses gain fields inside /v1: a client must never be told to refuse unknown ones."""
    schemas = doc["components"]["schemas"]
    closed = {name for name in _response_schemas(doc) if schemas[name].get("additionalProperties") is False}
    assert closed == set()


def test_request_schemas_are_closed(doc):
    schemas = doc["components"]["schemas"]
    for name in (
        "TranscriptionRequest",
        "TranscriptionOptions",
        "Diarization",
        "Retention",
        "SourceOnlyRetention",
        "ModelPins",
    ):
        assert schemas[name]["additionalProperties"] is False, name


def test_transcription_retention_keeps_its_0_1_0_component_name(doc):
    """The schema of a request property keeps its name inside /v1 (oasdiff rates a new name as
    breaking): `TranscriptionRequest.retention` stays `Retention`, which only gains fields."""
    retention = doc["components"]["schemas"]["TranscriptionRequest"]["properties"]["retention"]
    assert {"$ref": "#/components/schemas/Retention"} in retention["anyOf"]
    assert "transcript_days" in doc["components"]["schemas"]["Retention"]["properties"]


# The enum policy (see the document's description): closed enums in responses are only
# these; everything else a response names is an open string with ``x-known-values``.
CLOSED_IN_RESPONSES = {"JobStatus", "FileStatus", "WordTimings", "DiarizationMode", "SourceRetention", "FetchStatus"}
OPEN_FIELDS = {
    ("JobResource", "type"),
    ("JobResource", "stage"),
    ("FileResource", "role"),
    ("ErrorDetail", "code"),
    ("FieldError", "code"),
    ("JobError", "code"),
    ("JobWarning", "code"),
    ("JobEvent", "kind"),
}


def test_the_enum_policy(doc):
    schemas = doc["components"]["schemas"]
    in_responses = {name for name in _response_schemas(doc) if "enum" in schemas[name]}
    assert in_responses <= CLOSED_IN_RESPONSES, in_responses - CLOSED_IN_RESPONSES
    for model, field in OPEN_FIELDS:
        prop = schemas[model]["properties"][field]
        types = [p.get("type") for p in prop["anyOf"]] if "anyOf" in prop else [prop.get("type")]
        assert "string" in types and "enum" not in json.dumps(prop), (model, field)
        assert prop["x-known-values"], (model, field)
    assert "worker_crashed" in schemas["JobError"]["properties"]["code"]["x-known-values"]
    assert "enum policy" in doc["info"]["description"].lower()


def test_the_api_major_and_the_release(doc):
    from specivo_speech.core.release import release_version

    assert doc["info"]["x-api-major"] == 1
    assert doc["info"]["version"] == release_version()


def test_every_409_carries_retry_after_and_creates_a_location(doc):
    for method, path, operation in _operations(doc):
        if "409" in operation["responses"]:
            assert "Retry-After" in operation["responses"]["409"]["headers"], (method, path)
    for method, path in (("post", "/v1/files"), ("post", "/v1/transcriptions")):
        responses = doc["paths"][path][method]["responses"]
        success = responses["201" if path == "/v1/files" else "202"]
        assert "Location" in success["headers"], path


def test_a_transcription_request_refuses_unknown_fields():
    file_id = "0193b2f0-5b11-7aa0-8f3e-1c9d4b7a6e52"
    TranscriptionRequest.model_validate({"file_id": file_id, "language": "th", "diarization": {"mode": "off"}})
    with pytest.raises(ValidationError):
        TranscriptionRequest.model_validate({"file_id": file_id, "hints": ["release train"]})
    with pytest.raises(ValidationError):
        TranscriptionRequest.model_validate({"file_id": file_id, "language": "English"})
    with pytest.raises(ValidationError):
        TranscriptionRequest.model_validate({"file_id": file_id, "retention": {"audio_days": 3}})
    # Added in 0.2.0.
    TranscriptionRequest.model_validate({"file_id": file_id, "retention": {"transcript_days": 3}})


SAMPLE_TRANSCRIPT = {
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
        "duration_ms": 24000,
        "channels": 1,
        "timeline": {"file_id": "0193b2f0-5b11-7aa0-8f3e-1c9d4b7a6e52", "edit_id": None, "derived_from": None},
    },
    "request": {"language": "auto", "word_timings": "preferred", "diarization": "required"},
    "languages": [{"code": "th", "speech_ms": 4640, "share": 0.56}, {"code": "en", "speech_ms": 3590, "share": 0.44}],
    "stages": [
        {"stage": "recognition", "status": "ok", "model": "whisper-large-v3", "location": "local", "device": "cpu"},
        {"stage": "alignment", "status": "partial", "reason": "no_model", "future_field": 1},
    ],
    "speakers": [
        {"id": "S1", "label": "Speaker 1", "speech_ms": 4640, "segment_count": 1, "sample_ranges": []},
        {"id": "S2", "label": "Speaker 2", "speech_ms": 3590, "segment_count": 1, "sample_ranges": []},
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
            "words": [{"w": "Sure,", "start_ms": 20310, "end_ms": 20640, "conf": 0.98}],
            "word_timings": "aligned",
            "flags": [],
        },
    ],
    "warnings": [{"code": "word_timings_unavailable", "stage": "alignment", "message": "No aligner for th."}],
    "stats": {"segment_count": 2, "word_count": 14, "speech_ms": 8230},
}


def test_the_design_sample_is_a_valid_version_1_transcript():
    transcript = Transcript.model_validate(SAMPLE_TRANSCRIPT)
    # Unknown fields survive a round trip: readers ignore them, the format only adds fields.
    assert transcript.model_dump(mode="json")["stages"][1]["future_field"] == 1
