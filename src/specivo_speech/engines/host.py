"""The model host: a worker's stage adapters and their models, loaded on demand.

It replaces the model manager, which held one whole engine. It holds:

- one recogniser (a registry model; asking for another unloads the one before);
- the voice activity model (``silero-vad``, small, kept once loaded);
- the aligner (one language's model at a time, loaded with the first segments of that
  language: nothing is preloaded);
- the diarizer, offered only with a Hugging Face token (``HF_TOKEN``).

``adapter(kind, model_id)`` gives the adapter without loading it; ``load(kind,
model_id)`` loads its model (the runner calls it before a stage is timed). ``release``
unloads everything (idle unload, shutdown). Memory budgets and eviction are the model
pool's (later); this host only loads what a job needs and keeps it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from specivo_speech.engines.memory import trim_process_memory
from specivo_speech.registry import model_registry as reg

log = logging.getLogger("daemon.model_host")

Kind = Literal["vad", "recognizer", "aligner", "diarizer"]


def _silero() -> Any:
    from specivo_speech.engines.silero import SileroVad

    return SileroVad()


def _whisper() -> Any:
    from specivo_speech.engines.whisper import WhisperRecognizer

    return WhisperRecognizer()


def _gigaam() -> Any:
    from specivo_speech.engines.gigaam_asr import GigaAMRecognizer

    return GigaAMRecognizer()


def _aligner() -> Any:
    from specivo_speech.engines.align import Wav2Vec2Aligner

    return Wav2Vec2Aligner()


# The recogniser adapter of each registry engine.
RECOGNIZERS: dict[str, Callable[[], Any]] = {"whisperx": _whisper, "gigaam": _gigaam}


def _diarizer_factory(token: str | None) -> Callable[[], Any]:
    def make() -> Any:
        from specivo_speech.engines.diarize import PyannoteDiarizer

        return PyannoteDiarizer(token=token)

    return make


@dataclass
class ModelHost:
    device: str
    compute_type: str
    hf_token: str | None = field(default=None, repr=False)
    diarize_device: str | None = None
    recognizers: Mapping[str, Callable[[], Any]] = field(default_factory=lambda: dict(RECOGNIZERS))
    vad_factory: Callable[[], Any] = _silero
    aligner_factory: Callable[[], Any] = _aligner
    diarizer_factory: Callable[[], Any] | None = None
    _recognizer: Any = None
    _recognizer_id: str | None = None
    _others: dict[str, Any] = field(default_factory=dict)
    _loaded: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.diarizer_factory is None and self.hf_token:
            self.diarizer_factory = _diarizer_factory(self.hf_token)

    # -- what the daemon asks --------------------------------------------------

    def current_id(self) -> str | None:
        """The recogniser model held now."""
        return self._recognizer_id

    def ensure(self, model_id: str) -> reg.ModelSpec:
        """Load the recogniser of ``model_id`` (a no-op when it is the one held)."""
        spec = _spec(model_id)
        self.load("recognizer", model_id)
        return spec

    def can_diarize(self) -> bool:
        return self.diarizer_factory is not None

    def release(self) -> None:
        """Unload every model and give the memory back."""
        for adapter in [self._recognizer, *self._others.values()]:
            if adapter is not None:
                _unload(adapter)
        self._recognizer, self._recognizer_id = None, None
        self._others.clear()
        self._loaded.clear()
        trim_process_memory()

    # -- what a job's plan asks ------------------------------------------------

    def adapter(self, kind: Kind, model_id: str | None = None) -> Any:
        """The adapter (not loaded yet); for ``recognizer`` the one of ``model_id``."""
        if kind == "recognizer":
            return self._recognizer_for(model_id or "")
        if kind not in self._others:
            self._others[kind] = self._factory(kind)()
        return self._others[kind]

    def load(self, kind: Kind, model_id: str | None = None) -> None:
        adapter = self.adapter(kind, model_id)
        key = f"recognizer:{model_id}" if kind == "recognizer" else kind
        if key in self._loaded:
            return
        spec = _spec(model_id or "") if kind == "recognizer" else None
        device = self.diarize_device or self.device if kind == "diarizer" else self.device
        log.info("Loading %s%s on %s", kind, f" {model_id}" if model_id else "", device)
        adapter.load(spec, device, self.compute_type)
        self._loaded.add(key)

    def _recognizer_for(self, model_id: str) -> Any:
        if model_id != self._recognizer_id:
            spec = _spec(model_id)
            if self._recognizer is not None:
                _unload(self._recognizer)
                self._loaded.discard(f"recognizer:{self._recognizer_id}")
                trim_process_memory()
            factory = self.recognizers.get(spec.engine)
            if factory is None:
                raise reg.ComboError(f"no recogniser adapter for engine '{spec.engine}'")
            self._recognizer, self._recognizer_id = factory(), model_id
        return self._recognizer

    def _factory(self, kind: Kind) -> Callable[[], Any]:
        if kind == "vad":
            return self.vad_factory
        if kind == "aligner":
            return self.aligner_factory
        if kind == "diarizer" and self.diarizer_factory is not None:
            return self.diarizer_factory
        raise ValueError(f"no {kind} adapter on this worker")


def _spec(model_id: str) -> reg.ModelSpec:
    spec = reg.get(model_id)
    if spec is None:
        raise reg.ComboError(f"unknown model '{model_id}'")
    return spec


def _unload(adapter: Any) -> None:
    try:
        adapter.unload()
    except Exception as exc:
        log.warning("unloading %s failed: %s", type(adapter).__name__, exc)
