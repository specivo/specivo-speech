"""An unloaded model is really gone, also when its library keeps the frames of its first import
(then everything in their local variables lives as long as the process)."""

from __future__ import annotations

import gc
import importlib
import importlib.abc
import importlib.machinery
import sys
import types
import weakref
from typing import Any

import pytest

from specivo_speech.engines import align, gigaam_asr, whisper
from specivo_speech.registry import catalogue


class _Weights:
    """Stands for a library's model; ``made`` holds it weakly."""

    made: weakref.ref[_Weights]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.model = types.SimpleNamespace(is_multilingual=True)
        _Weights.made = weakref.ref(self)


class _FrameKeeper(types.ModuleType):
    """A library module that keeps the frame of whoever takes a name from it, for ever."""

    def __init__(self, name: str, **names: Any) -> None:
        super().__init__(name)
        self.__dict__["_names"], self.__dict__["kept"] = names, []
        self.__path__ = []

    def __getattr__(self, name: str) -> Any:
        if name not in self.__dict__["_names"]:
            raise AttributeError(name)
        self.__dict__["kept"].append(sys._getframe(1))
        return self.__dict__["_names"][name]


def _whisper(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _FrameKeeper]:
    library = _FrameKeeper("whisperx.asr", WhisperModel=_Weights)
    options = _FrameKeeper("faster_whisper.transcribe", TranscriptionOptions=dict)
    monkeypatch.setitem(sys.modules, "whisperx", types.ModuleType("whisperx"))
    monkeypatch.setitem(sys.modules, "whisperx.asr", library)
    monkeypatch.setitem(sys.modules, "faster_whisper", types.ModuleType("faster_whisper"))
    monkeypatch.setitem(sys.modules, "faster_whisper.transcribe", options)
    monkeypatch.setattr(whisper.installed, "require", lambda model, where: "/unused")
    return whisper.WhisperRecognizer(), library


class _KeepingFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Finds an empty module ``name``, and keeps the frames of its first import for ever."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.kept: list[types.FrameType] = []

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> Any:
        if name != self.name:
            return None
        self.kept.append(sys._getframe())
        return importlib.machinery.ModuleSpec(name, self)

    def create_module(self, spec: Any) -> None:
        return None

    def exec_module(self, module: Any) -> None:
        return None


def _aligner(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _FrameKeeper]:
    name = "whisperx.alignment"

    def load_align_model(**kwargs: Any) -> Any:
        importlib.import_module(name)  # as whisperx does: not before its first use
        return _Weights(), {}

    library = _FrameKeeper("whisperx", load_align_model=load_align_model)
    monkeypatch.setitem(sys.modules, "whisperx", library)
    monkeypatch.setitem(sys.modules, name, types.ModuleType(name))  # so that the end of the test removes it
    monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [_KeepingFinder(name), *sys.meta_path])
    monkeypatch.setattr(align.installed, "require", lambda model, where: "/unused")
    monkeypatch.setattr(align.models_dir, "ensure_punkt", lambda settings: "")
    return align.Wav2Vec2Aligner(), library


def _gigaam(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _FrameKeeper]:
    pytest.importorskip("torch")
    library = _FrameKeeper("gigaam", load_model=_Weights)
    monkeypatch.setitem(sys.modules, "gigaam", library)
    monkeypatch.setattr(gigaam_asr, "checkpoint_dir", lambda model, settings: "/unused")
    return gigaam_asr.GigaAMRecognizer(), library


@pytest.mark.parametrize(
    ("engine", "model_id"),
    [(_whisper, "whisper-small"), (_aligner, "wav2vec2-base-960h-en"), (_gigaam, "gigaam-v4-ctc")],
)
def test_an_unloaded_model_is_freed(engine: Any, model_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, library = engine(monkeypatch)
    adapter.load(catalogue.cached().require(model_id), "cpu")
    assert library.kept and _Weights.made() is not None
    adapter.unload()
    gc.collect()
    assert _Weights.made() is None, "a kept frame still holds the model"
