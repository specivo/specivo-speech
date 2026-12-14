"""``pyannote``: speaker diarization with pyannote's community-1 pipeline (through
WhisperX's wrapper), over the whole file so speakers stay consistent across it.

The pipeline is gated on the model hub: ``models install pyannote-community-1
--accept-terms pyannote-community-1`` downloads it once with a Hugging Face token
(``HF_TOKEN``) of an account that accepted its terms. The worker loads it from its
directory under ``MODELS_DIR`` and needs no token.

Speakers are named ``S1``, ``S2``, ... in the order they first speak.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from specivo_speech.core import models_dir
from specivo_speech.core.settings import load_engine_settings
from specivo_speech.engines import recognition_audio
from specivo_speech.engines.memory import free_device_memory, out_of_memory_as_exhausted
from specivo_speech.engines.versions import library_version
from specivo_speech.registry import installed
from specivo_speech.stages.protocols import ModelEntry, StageContext
from specivo_speech.stages.types import AdapterInfo, AudioRef, DiarizeOptions, Turn

# A turn as the pipeline gives it: start and end in seconds, and its own label.
RawTurn = tuple[float, float, str]


class DiarizeBackend(Protocol):
    def __call__(self, pcm: Any, options: DiarizeOptions, progress: Callable[[float], None]) -> list[RawTurn]: ...


@dataclass
class _Pipeline:
    pipeline: Any

    def __call__(self, pcm: Any, options: DiarizeOptions, progress: Callable[[float], None]) -> list[RawTurn]:
        frame = self.pipeline(
            pcm,
            num_speakers=options.num_speakers,
            min_speakers=options.min_speakers,
            max_speakers=options.max_speakers,
            progress_callback=lambda pct: progress(pct / 100),
        )
        return [(float(r.start), float(r.end), str(r.speaker)) for r in frame.itertuples()]


def _load_backend(model: ModelEntry, device: str) -> DiarizeBackend:
    from whisperx.diarize import DiarizationPipeline

    settings = load_engine_settings()
    # The pipeline's directory (config.yaml and its models) installed by `models install`.
    path = installed.require(model, settings.models_dir)
    with models_dir.loading(f"the diarization pipeline {model.id}", model.id, settings):
        # Never in a local variable here: the import's frames stay alive (``engines.whisper._load_backend``).
        return _Pipeline(DiarizationPipeline(model_name=str(path), token=None, device=device))


@dataclass
class PyannoteDiarizer:
    """``Diarizer``. ``backend`` loads the pipeline (a fake in tests)."""

    backend: Callable[[ModelEntry, str], DiarizeBackend] = _load_backend
    _pipeline: DiarizeBackend | None = None

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="pyannote", library="pyannote.audio", version=library_version("pyannote.audio"))

    def load(self, model: ModelEntry | None = None, device: str = "cpu", compute_type: str = "") -> None:
        if model is None:
            raise ValueError("a diarizer loads a catalogue entry")
        if self._pipeline is None:
            self._pipeline = self.backend(model, device)

    def unload(self) -> None:
        if self._pipeline is not None:
            self._pipeline = None
            free_device_memory()

    def diarize(self, audio: AudioRef, options: DiarizeOptions, *, ctx: StageContext) -> list[Turn]:
        if self._pipeline is None:
            raise RuntimeError("the diarization pipeline is not loaded")
        ctx.check()
        pcm = recognition_audio.read_pcm(audio.path)

        def progress(fraction: float) -> None:
            ctx.check()  # a safe point inside the pipeline: its hook passes the stop up
            ctx.report(fraction)

        with out_of_memory_as_exhausted("separating speakers"):
            raw = self._pipeline(pcm, options, progress)
        return named_turns(raw, audio.duration_ms)


def named_turns(raw: list[RawTurn], duration_ms: int) -> list[Turn]:
    """The pipeline's turns in time order, clamped to the audio, with speakers renamed
    ``S1``, ``S2``, ... by first appearance."""
    names: dict[str, str] = {}
    turns = []
    for start, end, label in sorted(raw, key=lambda t: (t[0], t[1])):
        start_ms = min(max(0, round(start * 1000)), duration_ms)
        end_ms = min(max(start_ms, round(end * 1000)), duration_ms)
        if end_ms <= start_ms:
            continue
        name = names.setdefault(label, f"S{len(names) + 1}")
        turns.append(Turn(start_ms=start_ms, end_ms=end_ms, speaker=name))
    return turns
