"""Model and diarization resolution: at submission (API) and in the worker."""

from __future__ import annotations

from specivo_speech.registry import model_registry as reg
from specivo_speech.workers.transcribe_job import diarize_method_for


def test_resolve_model_precedence():
    # the requested model wins
    assert reg.resolve_model_id("gigaam-v4-ctc", "medium", "whisper-large-v3") == "gigaam-v4-ctc"
    # then the quality alias
    assert reg.resolve_model_id(None, "medium", "whisper-large-v3") == "whisper-medium"
    # then the configured default, then the registry's
    assert reg.resolve_model_id(None, None, "whisper-small") == "whisper-small"
    assert reg.resolve_model_id(None, None, None) == reg.DEFAULT_MODEL_ID


def test_resolve_diarize_method_precedence():
    whisper = reg.get("whisper-large-v3")
    gigaam = reg.get("gigaam-v4-ctc")
    assert whisper is not None and gigaam is not None
    # explicit method wins
    assert diarize_method_for("none", False, whisper) == "none"
    assert diarize_method_for("pyannote", True, whisper) == "pyannote"
    # derived from no_diarize
    assert diarize_method_for(None, True, whisper) == "none"
    # default pyannote for whisper
    assert diarize_method_for(None, False, whisper) == "pyannote"
    # forced none when the model cannot diarize
    assert diarize_method_for("pyannote", False, gigaam) == "none"
