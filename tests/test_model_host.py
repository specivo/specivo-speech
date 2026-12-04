"""The model host: adapters made on demand by catalogue entry, loaded once, one model
per kind at a time; what the worker can load comes from the models directory."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.engines import memory
from specivo_speech.engines.host import ModelHost
from specivo_speech.registry import catalogue
from specivo_speech.registry.catalogue import UnknownModel


@dataclass
class Fake:
    name: str
    loads: list[tuple[Any, str, str]] = field(default_factory=list)
    unloads: int = 0
    models: dict[str, Any] = field(default_factory=dict)

    def load(self, model: Any, device: str, compute_type: str) -> None:
        self.loads.append((model.id if model is not None else None, device, compute_type))

    def unload(self) -> None:
        self.unloads += 1

    def use(self, models: dict[str, Any]) -> None:
        self.models = dict(models)


@dataclass
class Made:
    items: list[Fake] = field(default_factory=list)

    def factory(self, name: str):
        def make() -> Fake:
            self.items.append(Fake(name))
            return self.items[-1]

        return make


def _host(made: Made, models_dir: Path) -> ModelHost:
    names = ("silero-vad", "faster-whisper", "gigaam", "wav2vec2-align", "pyannote")
    return ModelHost(
        device="cpu",
        compute_type="int8",
        catalogue=catalogue.cached(),
        models_dir=models_dir,
        diarize_device="mps",
        adapters={name: made.factory(name) for name in names},
    )


def test_one_recogniser_at_a_time(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    trims: list[int] = []
    monkeypatch.setattr("specivo_speech.engines.host.trim_process_memory", lambda: trims.append(1))
    made = Made()
    host = _host(made, tmp_path)
    host.load("recognizer", "whisper-small")
    host.load("recognizer", "whisper-small")
    whisper = made.items[0]
    assert whisper.loads == [("whisper-small", "cpu", "int8")] and host.current_id() == "whisper-small"
    assert host.loaded_ids() == ["whisper-small"]
    host.load("recognizer", "gigaam-v4-ctc")
    assert whisper.unloads == 1 and trims == [1] and host.current_id() == "gigaam-v4-ctc"
    assert made.items[-1].name == "gigaam"


def test_an_unknown_model_or_one_of_another_kind_is_refused(tmp_path: Path) -> None:
    host = _host(Made(), tmp_path)
    with pytest.raises(UnknownModel):
        host.adapter("recognizer", "no-such-model")
    with pytest.raises(UnknownModel, match="is a vad"):
        host.adapter("recognizer", "silero-vad-v6")


def test_stage_models_load_once_and_release_unloads_all(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("specivo_speech.engines.host.trim_process_memory", lambda: None)
    made = Made()
    host = _host(made, tmp_path)
    vad = host.adapter("vad", "silero-vad-v6")
    assert vad.loads == [], "made, not loaded"
    host.load("vad", "silero-vad-v6")
    host.load("vad", "silero-vad-v6")
    host.load("diarizer", "pyannote-community-1")
    assert vad.loads == [("silero-vad-v6", "cpu", "int8")]
    assert host.adapter("diarizer", "pyannote-community-1").loads == [("pyannote-community-1", "mps", "int8")], (
        "diarization on its own device"
    )
    aligner = host.aligner({"th": "wav2vec2-large-xlsr-53-th"})
    assert aligner.models["th"].id == "wav2vec2-large-xlsr-53-th"
    host.load("recognizer", "whisper-base")
    host.release()
    assert all(item.unloads == 1 for item in made.items) and host.current_id() is None
    host.load("vad", "silero-vad-v6")
    assert len(made.items[-1].loads) == 1, "made again after a release"


def test_loadable_checks_each_kind_on_the_device_it_loads_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    by_device = {"cpu": ["whisper-small", "pyannote-community-1"], "mps": ["pyannote-community-1", "whisper-base"]}
    seen: list[Any] = []

    def loadable_ids(cat: Any, models_dir: Path, devices: Any) -> list[str]:
        seen.append((models_dir, list(devices)))
        return by_device[next(iter(devices))]

    monkeypatch.setattr("specivo_speech.registry.installed.loadable_ids", loadable_ids)
    # recognition on cpu, diarization on mps: whisper-base (mps only) is not loadable here
    assert sorted(_host(Made(), tmp_path).loadable()) == ["pyannote-community-1", "whisper-small"]
    assert seen == [(tmp_path, ["cpu"]), (tmp_path, ["mps"])]


def test_out_of_memory_is_recognised() -> None:
    assert memory.is_out_of_memory(RuntimeError("CUDA failed with error out of memory"))
    assert not memory.is_out_of_memory(RuntimeError("shape mismatch"))
