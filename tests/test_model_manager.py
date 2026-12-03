from pathlib import Path

from specivo_speech.engines.model_manager import ModelManager
from specivo_speech.registry import model_registry as reg


class FakeEngine:
    def __init__(self, name):
        self.name = name
        self.loaded = None
        self.unloaded = False

    def load(self, spec, device, compute_type, hf_token, diarize_device=None):
        self.loaded = spec.id

    def unload(self):
        self.unloaded = True

    def transcribe(self, filepath, language, diarize_method):
        return {
            "result": {"segments": []},
            "detected_language": language,
            "model_name": self.name,
            "duration_secs": 1.0,
        }


def _factory(created):
    def make(engine_name):
        eng = FakeEngine(engine_name)
        created.append(eng)
        return eng

    return make


def test_manager_loads_once_and_reuses():
    created = []
    m = ModelManager("cpu", "int8", None, engine_factory=_factory(created))
    m.ensure("whisper-large-v3")
    m.ensure("whisper-large-v3")  # same id -> no reload
    assert len(created) == 1
    assert created[0].loaded == "whisper-large-v3"


def test_manager_swaps_on_change():
    created = []
    m = ModelManager("cpu", "int8", None, engine_factory=_factory(created))
    m.ensure("whisper-large-v3")
    m.ensure("gigaam-v4-ctc")
    assert len(created) == 2
    assert created[0].unloaded is True  # previous engine unloaded
    assert created[1].loaded == "gigaam-v4-ctc"
    assert m.current_id() == "gigaam-v4-ctc"


def test_manager_transcribe_routes_to_current_engine():
    created = []
    m = ModelManager("cpu", "int8", None, engine_factory=_factory(created))
    raw = m.transcribe("whisper-small", Path("/x.mp3"), "en", "none")
    assert raw["model_name"] == "whisperx"  # FakeEngine got engine_name "whisperx"


def test_manager_unknown_model_raises():
    m = ModelManager("cpu", "int8", None, engine_factory=_factory([]))
    try:
        m.ensure("nope")
        raise AssertionError("expected ComboError")
    except reg.ComboError:
        pass


def test_release_unloads_drops_and_trims(monkeypatch):
    from specivo_speech.engines import model_manager as mm

    trims = []
    monkeypatch.setattr(mm, "trim_process_memory", lambda: trims.append(1))
    created = []
    m = ModelManager("cpu", "int8", None, engine_factory=_factory(created))
    m.ensure("gigaam-v4-ctc")
    m.release()
    assert created[0].unloaded and m.current_id() is None and m.current_engine() is None
    assert trims == [1]
    m.release()  # nothing loaded: no-op
    assert trims == [1]


def test_trim_process_memory_is_safe_here():
    from specivo_speech.engines.base import trim_process_memory

    trim_process_memory()  # no-op on macOS, malloc_trim on Linux/glibc


def test_preload_flag(monkeypatch):
    from specivo_speech.core.settings import load_daemon_settings

    monkeypatch.delenv("PRELOAD_MODEL", raising=False)
    assert load_daemon_settings().preload_model is True
    monkeypatch.setenv("PRELOAD_MODEL", "false")
    assert load_daemon_settings().preload_model is False
