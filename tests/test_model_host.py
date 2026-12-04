"""The model host: adapters made on demand, loaded once, one recogniser at a time."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from specivo_speech.engines import memory
from specivo_speech.engines.host import ModelHost
from specivo_speech.registry import model_registry as reg


@dataclass
class Fake:
    name: str
    loads: list[tuple[Any, str, str]] = field(default_factory=list)
    unloads: int = 0

    def load(self, model: Any, device: str, compute_type: str) -> None:
        self.loads.append((model.id if model is not None else None, device, compute_type))

    def unload(self) -> None:
        self.unloads += 1


@dataclass
class Made:
    items: list[Fake] = field(default_factory=list)

    def factory(self, name: str):
        def make() -> Fake:
            self.items.append(Fake(name))
            return self.items[-1]

        return make


def _host(made: Made, token: str | None = None) -> ModelHost:
    return ModelHost(
        device="cpu",
        compute_type="int8",
        hf_token=token,
        diarize_device="mps",
        recognizers={"whisperx": made.factory("whisper"), "gigaam": made.factory("gigaam")},
        vad_factory=made.factory("vad"),
        aligner_factory=made.factory("aligner"),
        diarizer_factory=made.factory("diarizer") if token else None,
    )


def test_one_recogniser_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    trims: list[int] = []
    monkeypatch.setattr("specivo_speech.engines.host.trim_process_memory", lambda: trims.append(1))
    made = Made()
    host = _host(made)
    assert host.ensure("whisper-small").id == "whisper-small"
    host.ensure("whisper-small")
    whisper = made.items[0]
    assert whisper.loads == [("whisper-small", "cpu", "int8")] and host.current_id() == "whisper-small"
    host.ensure("gigaam-v4-ctc")
    assert whisper.unloads == 1 and trims == [1] and host.current_id() == "gigaam-v4-ctc"
    with pytest.raises(reg.ComboError):
        host.ensure("no-such-model")


def test_stage_models_load_once_and_release_unloads_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("specivo_speech.engines.host.trim_process_memory", lambda: None)
    made = Made()
    host = _host(made, token="hub-token")
    assert host.can_diarize()
    vad = host.adapter("vad")
    assert vad.loads == [], "made, not loaded"
    host.load("vad")
    host.load("vad")
    host.load("diarizer")
    host.load("aligner")
    assert vad.loads == [(None, "cpu", "int8")]
    assert host.adapter("diarizer").loads == [(None, "mps", "int8")], "diarization on its own device"
    host.ensure("whisper-base")
    host.release()
    assert all(item.unloads == 1 for item in made.items) and host.current_id() is None
    host.load("vad")
    assert len(made.items[-1].loads) == 1, "made again after a release"


def test_no_token_no_diarizer() -> None:
    host = _host(Made())
    assert not host.can_diarize()
    with pytest.raises(ValueError):
        host.adapter("diarizer")
    assert "hub-token" not in repr(_host(Made(), token="hub-token"))


def test_out_of_memory_is_recognised() -> None:
    assert memory.is_out_of_memory(RuntimeError("CUDA failed with error out of memory"))
    assert not memory.is_out_of_memory(RuntimeError("shape mismatch"))
