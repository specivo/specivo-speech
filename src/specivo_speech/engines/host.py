"""The model host: a worker's stage adapters and their models, loaded on demand.

It holds, for the jobs this worker runs one at a time:

- one recogniser (a catalogue model; asking for another unloads the one before);
- the voice activity model (``silero-vad-v6``, small, kept once loaded);
- the aligner (one language's model at a time, loaded with the first segments of that
  language; the job's plan says which catalogue entry serves each language);
- the diarizer.

Every model comes from the catalogue and is loaded from its directory under
``MODELS_DIR``; one that is not installed fails to load with ``ModelNotInstalled``.
``loadable()`` lists what this worker can load (it registers that list).

``adapter(kind, model_id)`` gives the adapter without loading it; ``load(kind,
model_id)`` loads its model (the runner calls it before a stage is timed). ``release``
unloads everything (idle unload, shutdown). Memory budgets and eviction are the model
pool's (later); this host only loads what a job needs and keeps it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from specivo_speech.engines.memory import trim_process_memory
from specivo_speech.registry import installed
from specivo_speech.registry.catalogue import Catalogue, ModelEntry, UnknownModel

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


def _pyannote() -> Any:
    from specivo_speech.engines.diarize import PyannoteDiarizer

    return PyannoteDiarizer()


# The adapter of each catalogue ``adapter`` name.
ADAPTERS: dict[str, Callable[[], Any]] = {
    "silero-vad": _silero,
    "faster-whisper": _whisper,
    "gigaam": _gigaam,
    "wav2vec2-align": _aligner,
    "pyannote": _pyannote,
}
ALIGNER_ADAPTER = "wav2vec2-align"


@dataclass
class _Held:
    model_id: str | None
    adapter: Any
    loaded: bool = False


@dataclass
class ModelHost:
    device: str
    compute_type: str
    catalogue: Catalogue
    models_dir: Path
    diarize_device: str | None = None
    adapters: Mapping[str, Callable[[], Any]] = field(default_factory=lambda: dict(ADAPTERS))
    _held: dict[str, _Held] = field(default_factory=dict)

    # -- what the daemon asks --------------------------------------------------

    def current_id(self) -> str | None:
        """The recogniser model held now."""
        held = self._held.get("recognizer")
        return held.model_id if held is not None else None

    def loaded_ids(self) -> list[str]:
        """Every model loaded now (the recogniser first)."""
        order = ("recognizer", "vad", "aligner", "diarizer")
        return [h.model_id for k in order if (h := self._held.get(k)) and h.loaded and h.model_id]

    def loadable(self) -> list[str]:
        """The catalogue ids this worker can load: installed, adapter importable, and
        listed for the device it would load them on (diarizers: the diarization device;
        everything else: the worker's device)."""
        diarize = self.diarize_device or self.device
        found = set(installed.loadable_ids(self.catalogue, self.models_dir, [self.device]))
        if diarize != self.device:
            found = {i for i in found if self.catalogue.entries[i].kind != "diarizer"}
        found |= {
            i
            for i in installed.loadable_ids(self.catalogue, self.models_dir, [diarize])
            if self.catalogue.entries[i].kind == "diarizer"
        }
        return [e.id for e in self.catalogue if e.id in found]

    def release(self) -> None:
        """Unload every model and give the memory back."""
        for held in self._held.values():
            _unload(held.adapter)
        self._held.clear()
        trim_process_memory()

    # -- what a job's plan asks ------------------------------------------------

    def adapter(self, kind: Kind, model_id: str | None = None) -> Any:
        """The adapter (not loaded yet) of ``model_id``; one per kind is held, so asking
        for another model of a kind unloads the one before."""
        if kind == "aligner":
            return self._hold(kind, None, self._factory(ALIGNER_ADAPTER)).adapter
        entry = self._entry(kind, model_id)
        return self._hold(kind, entry.id, self._factory(entry.adapter)).adapter

    def aligner(self, models: Mapping[str, str]) -> Any:
        """The aligner, told which catalogue model serves each language (the plan's)."""
        adapter = self.adapter("aligner")
        adapter.use({language: self._entry("aligner", model_id) for language, model_id in models.items()})
        return adapter

    def load(self, kind: Kind, model_id: str | None = None) -> None:
        adapter = self.adapter(kind, model_id)
        held = self._held[kind]
        if held.loaded:
            return
        entry = None if kind == "aligner" else self._entry(kind, model_id)
        device = self.diarize_device or self.device if kind == "diarizer" else self.device
        log.info("Loading %s%s on %s", kind, f" {model_id}" if model_id else "", device)
        adapter.load(entry, device, self.compute_type)
        held.loaded = True

    def _hold(self, kind: str, model_id: str | None, factory: Callable[[], Any]) -> _Held:
        held = self._held.get(kind)
        if held is not None and held.model_id == model_id:
            return held
        if held is not None:
            _unload(held.adapter)
            trim_process_memory()
        self._held[kind] = _Held(model_id, factory())
        return self._held[kind]

    def _entry(self, kind: str, model_id: str | None) -> ModelEntry:
        entry = self.catalogue.get(model_id or "")
        if entry is None:
            raise UnknownModel(f"model '{model_id}' is not in the catalogue")
        if entry.kind != kind:
            raise UnknownModel(f"model '{model_id}' is a {entry.kind}, not a {kind}")
        return entry

    def _factory(self, adapter: str) -> Callable[[], Any]:
        factory = self.adapters.get(adapter)
        if factory is None:
            raise UnknownModel(f"no adapter '{adapter}' on this worker")
        return factory


def _unload(adapter: Any) -> None:
    try:
        adapter.unload()
    except Exception as exc:
        log.warning("unloading %s failed: %s", type(adapter).__name__, exc)
