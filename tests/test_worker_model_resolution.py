"""Tests for the worker's pure model/diarization resolution helpers.

These exercise `_resolve_model_ids` and `_resolve_diarize_method` without a
database connection, so they need no fixtures.
"""

from __future__ import annotations

from specivo_speech.workers import daemon as worker


def test_resolve_model_precedence():
    # file model wins
    assert (
        worker._resolve_model_ids("gigaam-v4-ctc", "whisper-small", None, None, default_model="whisper-large-v3")
        == "gigaam-v4-ctc"
    )
    # queue model next
    assert (
        worker._resolve_model_ids(None, "whisper-small", None, None, default_model="whisper-large-v3")
        == "whisper-small"
    )
    # quality alias next (file quality)
    assert worker._resolve_model_ids(None, None, "medium", None, default_model="whisper-large-v3") == "whisper-medium"
    # queue quality alias when file quality absent
    assert worker._resolve_model_ids(None, None, None, "small", default_model="whisper-large-v3") == "whisper-small"
    # settings default fallback
    assert worker._resolve_model_ids(None, None, None, None, default_model="whisper-large-v3") == "whisper-large-v3"


def test_resolve_diarize_method_precedence():
    from specivo_speech.registry import model_registry as reg

    whisper = reg.get("whisper-large-v3")
    gigaam = reg.get("gigaam-v4-ctc")
    # explicit method wins
    assert worker._resolve_diarize_method("none", None, False, whisper) == "none"
    # queue method used when file method absent
    assert worker._resolve_diarize_method(None, "pyannote", False, whisper) == "pyannote"
    # derived from no_diarize
    assert worker._resolve_diarize_method(None, None, True, whisper) == "none"
    # default pyannote for whisper
    assert worker._resolve_diarize_method(None, None, False, whisper) == "pyannote"
    # forced none for gigaam even if pyannote requested
    assert worker._resolve_diarize_method("pyannote", None, False, gigaam) == "none"
