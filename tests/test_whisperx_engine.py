import sys
import types
from pathlib import Path

import pytest


def _install_fake_audio_transcribe(monkeypatch, calls):
    fake = types.ModuleType("specivo_speech.engines.whisperx_script")

    def load_whisperx_model(model_name, language, threads, device, compute_type):
        calls["model_name"] = model_name
        return {"model": model_name}

    def load_align_model(language, device="cpu"):
        return ({"align": language}, {"meta": language})

    def load_diarization_pipeline(hf_token=None, device=None):
        return {"pipeline": True} if hf_token else None

    def transcribe_file_raw(
        filepath, whisper_model, align_data, diarize_pipeline, language, device="cpu", recognition_only=False
    ):
        calls["diarize_pipeline"] = diarize_pipeline
        calls["recognition_only"] = recognition_only
        calls["language"] = language
        return {
            "result": {"segments": []},
            "detected_language": language,
            "model_name": whisper_model["model"],
            "duration_secs": 1.0,
        }

    fake.load_whisperx_model = load_whisperx_model
    fake.load_align_model = load_align_model
    fake.load_diarization_pipeline = load_diarization_pipeline
    fake.transcribe_file_raw = transcribe_file_raw
    monkeypatch.setitem(sys.modules, "specivo_speech.engines.whisperx_script", fake)


def test_whisperx_engine_loads_and_transcribes(monkeypatch):
    from specivo_speech.engines.whisperx_engine import WhisperXEngine
    from specivo_speech.registry import model_registry as reg

    calls = {}
    _install_fake_audio_transcribe(monkeypatch, calls)

    eng = WhisperXEngine()
    eng.load(reg.get("whisper-large-v3"), device="cpu", compute_type="int8", hf_token="tok")
    assert calls["model_name"] == "large-v3"

    raw = eng.transcribe(Path("/x.mp3"), language="en", diarize_method="pyannote")
    assert raw["detected_language"] == "en"
    assert calls["diarize_pipeline"] == {"pipeline": True}
    assert calls["recognition_only"] is True

    # none skips diarization
    eng.transcribe(Path("/x.mp3"), language="en", diarize_method="none")
    assert calls["diarize_pipeline"] is None


def test_whisperx_engine_uses_thai_weights(monkeypatch):
    from specivo_speech.engines.whisperx_engine import WhisperXEngine
    from specivo_speech.registry import model_registry as reg

    calls = {}
    _install_fake_audio_transcribe(monkeypatch, calls)
    eng = WhisperXEngine()
    eng.load(reg.get("whisper-th-large-v3"), device="cpu", compute_type="int8", hf_token=None)
    assert calls["model_name"] == "biodatlab/whisper-th-large-v3-combined"


def test_the_daemon_refuses_audio_that_is_not_recognition_audio(tmp_path) -> None:
    """No fallback to WhisperX's own loader (it starts ffmpeg) in the daemon."""
    import soundfile

    from specivo_speech.core.errors import UnsupportedInput
    from specivo_speech.engines.whisperx_script import load_audio_16k

    stereo = tmp_path / "stereo.wav"
    soundfile.write(str(stereo), [[0.0, 0.0]] * 4410, 44100)
    with pytest.raises(UnsupportedInput):
        load_audio_16k(stereo, recognition_only=True)
