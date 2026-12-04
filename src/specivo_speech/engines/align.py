"""``wav2vec2-align``: word times by forced alignment with a wav2vec2 model per language
(WhisperX's alignment).

The model of a language is loaded on demand, the first time segments of that language
come, and replaces the model of the language before it: one aligner model is held at a
time. (There is no preloaded list of languages: each one costs about 1 GB.) Which model
serves a language is the job's plan: ``use()`` gives the adapter the catalogue entry of
each language (the planner chose them from the installed aligners); a language without
one is ``alignment_unavailable``. Every model is loaded from its directory under
``MODELS_DIR`` (``models install``): a Hugging Face checkpoint by path, a torchaudio
bundle by name with its weight file in that directory. Nothing is downloaded.

Each segment is aligned on its own, so the segments come back in the same number and
order: ``words`` filled with the words the aligner could time (a word it could not
time, a number for example, is left out), ``start``/``end`` from the first and last
timed word, ``word_source`` ``aligned``. A segment the aligner fails on keeps no words;
when every segment fails, the stage fails. Out of device memory stops the stage at once
(``ResourceExhausted``): every later segment would fail the same way.

Only each segment's own samples (with ``PAD_MS`` around them) are read from the file.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from specivo_speech.core import models_dir
from specivo_speech.core.settings import load_engine_settings
from specivo_speech.engines import recognition_audio
from specivo_speech.engines.memory import free_device_memory, is_out_of_memory
from specivo_speech.engines.versions import library_version
from specivo_speech.registry import installed
from specivo_speech.registry.catalogue import primary
from specivo_speech.stages.errors import PermanentStageError, ResourceExhausted, StageStopped
from specivo_speech.stages.protocols import ModelEntry, StageContext
from specivo_speech.stages.types import AdapterInfo, AudioRef, RecSegment, Word

log = logging.getLogger("daemon.engines.align")

MODEL_ID = "wav2vec2-align"
# Audio read around a segment, so a word at its edge is not cut.
PAD_MS = 500

# A word as the aligner times it: text, start and end in seconds (None: not timed), score.
TimedWord = tuple[str, float | None, float | None, float | None]


class AlignBackend(Protocol):
    """One language's loaded model."""

    def align(self, pcm: Any, text: str, start: float, end: float) -> list[TimedWord]:
        """The words of ``text``, spoken between ``start`` and ``end`` seconds of ``pcm``."""
        ...


@dataclass
class _Model:
    model: Any
    metadata: Any
    device: str

    def align(self, pcm: Any, text: str, start: float, end: float) -> list[TimedWord]:
        import whisperx

        result = whisperx.align(
            [{"text": text, "start": start, "end": end}],
            self.model,
            self.metadata,
            pcm,
            self.device,
            return_char_alignments=False,
        )
        return [(str(w.get("word", "")), w.get("start"), w.get("end"), w.get("score")) for w in result["word_segments"]]


def _load_backend(model: ModelEntry, language: str, device: str) -> AlignBackend:
    import whisperx

    settings = load_engine_settings()
    path = installed.require(model, settings.models_dir)
    bundle = model.options.get("torchaudio_bundle")
    # A torchaudio bundle by its name, its weight file in the model's directory; a
    # Hugging Face checkpoint by the directory itself.
    name, model_dir = (str(bundle), str(path)) if bundle else (str(path), None)
    try:
        with models_dir.loading(f"the aligner {model.id} ({language})", model.id, settings):
            # WhisperX's align() splits sentences with NLTK: its data must be installed.
            models_dir.ensure_punkt(settings)
            loaded, metadata = whisperx.load_align_model(
                language_code=language, device=device, model_name=name, model_dir=model_dir, model_cache_only=True
            )
    except ValueError as exc:  # WhisperX could not load the model
        raise PermanentStageError("alignment_unavailable", f"the aligner {model.id} did not load") from exc
    return _Model(loaded, metadata, device)


@dataclass
class Wav2Vec2Aligner:
    """``Aligner``. ``backend`` loads one language's model (a fake in tests); ``models``
    is the catalogue entry of each language (``use``)."""

    backend: Callable[[ModelEntry, str, str], AlignBackend] = _load_backend
    device: str = "cpu"
    models: Mapping[str, ModelEntry] = field(default_factory=dict)
    _language: str | None = None
    _model: AlignBackend | None = None

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="wav2vec2-align", library="whisperx", version=library_version("whisperx"))

    def load(self, model: ModelEntry | None = None, device: str = "cpu", compute_type: str = "") -> None:
        """Nothing is loaded yet: a language's model loads when its segments come."""
        self.device = device

    def use(self, models: Mapping[str, ModelEntry]) -> None:
        """The aligner of each language for the next job (its plan's choice)."""
        self.models = dict(models)

    def unload(self) -> None:
        if self._model is not None:
            self._model, self._language = None, None
            free_device_memory()

    @property
    def language(self) -> str | None:
        """The language whose model is loaded now."""
        return self._language

    def _for(self, language: str) -> AlignBackend:
        if self._model is None or self._language != language:
            entry = self.models.get(language) or self.models.get(primary(language))
            if entry is None:
                raise PermanentStageError("alignment_unavailable", f"no aligner installed for {language}")
            self.unload()  # one aligner model at a time
            self._model = self.backend(entry, language, self.device)
            self._language = language
        return self._model

    def align(
        self, audio: AudioRef, segments: Sequence[RecSegment], language: str, *, ctx: StageContext
    ) -> list[RecSegment]:
        if not segments:
            return []
        model = self._for(language)
        out: list[RecSegment] = []
        failures = 0
        last_error: Exception | None = None
        for i, segment in enumerate(segments):
            ctx.check()
            try:
                out.append(_aligned(model, audio, segment))
            except StageStopped:
                raise
            except Exception as exc:
                if is_out_of_memory(exc):
                    raise ResourceExhausted("out of device memory while aligning") from exc
                failures, last_error = failures + 1, exc
                out.append(replace(segment, words=(), word_source="aligned"))
            ctx.report((i + 1) / len(segments))
        if last_error is not None:
            log.warning("Alignment failed on %d of %d segments: %s", failures, len(segments), type(last_error).__name__)
            if failures == len(segments):
                raise last_error
        return out


def _aligned(model: AlignBackend, audio: AudioRef, segment: RecSegment) -> RecSegment:
    if not segment.text.strip():
        return segment
    from_ms = max(0, segment.start_ms - PAD_MS)
    to_ms = min(audio.duration_ms, segment.end_ms + PAD_MS) if audio.duration_ms else segment.end_ms + PAD_MS
    pcm = recognition_audio.read_pcm(audio.path, from_ms, to_ms)
    timed = model.align(pcm, segment.text, (segment.start_ms - from_ms) / 1000, (segment.end_ms - from_ms) / 1000)
    words = tuple(
        Word(
            w=text.strip(),
            start_ms=from_ms + _ms(start),
            end_ms=from_ms + max(_ms(start), _ms(end)),
            conf=_conf(score),
        )
        for text, start, end, score in timed
        if start is not None and end is not None and text.strip()
    )
    if not words:
        return replace(segment, words=(), word_source="aligned")
    return replace(
        segment,
        start_ms=words[0].start_ms,
        end_ms=max(words[-1].end_ms, words[0].start_ms),
        words=words,
        word_source="aligned",
    )


def _ms(seconds: float | None) -> int:
    return max(0, round(float(seconds or 0.0) * 1000))


def _conf(score: float | None) -> float | None:
    return min(max(float(score), 0.0), 1.0) if isinstance(score, (int, float)) else None
