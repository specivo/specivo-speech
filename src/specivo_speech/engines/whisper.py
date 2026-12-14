"""``faster-whisper``: recognition and language identification with Whisper through
CTranslate2, by WhisperX's batched generation.

As a ``LanguageIdentifier`` (the ``language_id`` stage) it scores each chunk it is given
with Whisper's language head (the chunk's first 30 s), restricted to the candidates and
to the model's own languages, and gives the five best scores renormalised over what is
allowed.

The adapter takes the core's chunks (at most ``MAX_CHUNK_MS``, cut at pauses), pads each
to Whisper's 30 s window and decodes them in batches with WhisperX's options (beam 5,
no timestamps, no conditioning on earlier text): the same decoding WhisperX's own
pipeline does over its own voice activity chunks. One segment per chunk; Whisper gives
no word times (the aligner does) and punctuated text.

A chunk routed to a language is decoded in it (the request's language reaches the
model). Chunks without one get the language Whisper detects once on the first 30 s of
speech (restricted to ``options.candidates`` when given), as WhisperX did on the first
30 s of the file; the adapter keeps it for the same audio, so a retry that gets only
the chunks still missing decodes them in the same language.

Only the samples of the chunks in hand are read from the file, a batch at a time.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from specivo_speech.core import models_dir
from specivo_speech.core.settings import load_engine_settings
from specivo_speech.engines import batching, recognition_audio
from specivo_speech.engines.memory import free_device_memory, out_of_memory_as_exhausted
from specivo_speech.engines.turns import FairLock
from specivo_speech.engines.versions import library_version
from specivo_speech.registry import installed
from specivo_speech.stages.protocols import ModelEntry, StageContext
from specivo_speech.stages.types import (
    AdapterInfo,
    AudioRef,
    Chunk,
    LanguageScore,
    LanguageSpan,
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
)

# Whisper's window.
MAX_CHUNK_MS = 30_000
_WINDOW_SAMPLES = 30 * 16000
DEFAULT_BATCH_SIZE = 16

_SPACES = re.compile(r"\s+")
# Scores a language span keeps (the checkpoint stays small).
SPAN_SCORES = 5

# WhisperX's decoding options (whisperx.asr.load_model, 3.8.5).
_OPTIONS: dict[str, Any] = {
    "beam_size": 5,
    "best_of": 5,
    "patience": 1,
    "length_penalty": 1,
    "repetition_penalty": 1,
    "no_repeat_ngram_size": 0,
    "temperatures": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
    "compression_ratio_threshold": 2.4,
    "log_prob_threshold": -1.0,
    "no_speech_threshold": 0.6,
    "condition_on_previous_text": False,
    "prompt_reset_on_temperature": 0.5,
    "initial_prompt": None,
    "prefix": None,
    "suppress_blank": True,
    "suppress_tokens": [-1],
    "without_timestamps": True,
    "max_initial_timestamp": 0.0,
    "word_timestamps": False,
    "prepend_punctuations": "\"'“¿([{-",
    "append_punctuations": "\"'.。,，!！?？:：”)]}、",
    "max_new_tokens": None,
    "clip_timestamps": None,
    "hallucination_silence_threshold": None,
    "hotwords": None,
}


class WhisperBackend(Protocol):
    """The loaded model."""

    def languages(self, pcm: Any) -> list[tuple[str, float]]:
        """Language codes with their probability, most likely first (up to 30 s given)."""
        ...

    def transcribe(self, pcms: Sequence[Any], language: str) -> list[str]:
        """The text of each piece (each at most 30 s), decoded in ``language``."""
        ...


@dataclass
class _Model:
    model: Any
    options: Any
    _tokenizers: dict[str, Any] = field(default_factory=dict)

    def _features(self, pcm: Any) -> Any:
        from whisperx.audio import log_mel_spectrogram

        piece = pcm[:_WINDOW_SAMPLES]
        n_mels = self.model.feat_kwargs.get("feature_size") or 80
        return log_mel_spectrogram(piece, n_mels=n_mels, padding=_WINDOW_SAMPLES - len(piece)).numpy()

    def languages(self, pcm: Any) -> list[tuple[str, float]]:
        encoded = self.model.encode(self._features(pcm))
        found = self.model.model.detect_language(encoded)[0]
        return [(token[2:-2], float(p)) for token, p in found]

    def _tokenizer(self, language: str) -> Any:
        if language not in self._tokenizers:
            from faster_whisper.tokenizer import Tokenizer

            multilingual = self.model.model.is_multilingual
            self._tokenizers[language] = Tokenizer(
                self.model.hf_tokenizer, multilingual, task="transcribe", language=language
            )
        return self._tokenizers[language]

    def transcribe(self, pcms: Sequence[Any], language: str) -> list[str]:
        import numpy as np

        features = np.stack([self._features(p) for p in pcms])
        out = self.model.generate_segment_batched(features, self._tokenizer(language), self.options)
        return list(out["text"])


def _load_backend(model: ModelEntry, device: str, compute_type: str) -> WhisperBackend:
    """The libraries first, the model in a call of its own. Their first import runs optuna's (a
    dependency of pyannote), which keeps the error of an optional import that failed, and with its
    traceback every frame that was running, this one included. A model in a local variable here
    would stay in memory after ``unload`` for the life of the process (4.4 GB of a card)."""
    from faster_whisper.transcribe import TranscriptionOptions
    from whisperx.asr import WhisperModel

    return _load_model(WhisperModel, TranscriptionOptions, model, device, compute_type)


def _load_model(
    model_class: Any, options_class: Any, model: ModelEntry, device: str, compute_type: str
) -> WhisperBackend:
    settings = load_engine_settings()
    # The CTranslate2 files installed in MODELS_DIR/<id>/ (`models install`); never a download.
    path = installed.require(model, settings.models_dir)
    with models_dir.loading(f"Whisper model {model.id}", model.id, settings):
        loaded = model_class(
            str(path),
            device=device,
            compute_type=compute_type,
            cpu_threads=settings.whisper_threads,
            local_files_only=True,
        )
    options = options_class(**{**_OPTIONS, "multilingual": loaded.model.is_multilingual})
    return _Model(loaded, options)


@dataclass
class WhisperRecognizer:
    """``Recognizer``. ``backend`` loads the model (a fake in tests)."""

    backend: Callable[[ModelEntry, str, str], WhisperBackend] = _load_backend
    batch_size: int | None = None
    _model: WhisperBackend | None = None
    _languages: tuple[str, ...] = ()
    # The language detected for an audio file: (its identity, the language).
    _detected_for: tuple[tuple[str, int, int], str] | None = None
    # Held around each call of the model (``engines.turns``).
    _turn: FairLock = field(default_factory=FairLock)

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="faster-whisper", library="faster-whisper", version=library_version("faster-whisper"))

    def capabilities(self) -> RecognizerCapabilities:
        return RecognizerCapabilities(
            native_word_timings=False,
            punctuates=True,
            detects_language=not self._languages,
            max_chunk_ms=MAX_CHUNK_MS,
            languages=self._languages,
        )

    def load(self, model: ModelEntry | None, device: str = "cpu", compute_type: str = "int8") -> None:
        if model is None:
            raise ValueError("a Whisper recogniser loads a catalogue entry")
        if self.batch_size is None:
            self.batch_size = load_engine_settings().whisper_batch_size
        # A model that detects the language decodes any of its languages; one that does
        # not (a fine-tune for one language) is held to its own.
        self._languages = () if model.detects_language else model.languages
        self._model = self.backend(model, device, compute_type)

    def unload(self) -> None:
        self._model, self._detected_for = None, None
        free_device_memory()

    def identify(
        self, audio: AudioRef, chunks: Sequence[Chunk], candidates: Sequence[str] | None, *, ctx: StageContext
    ) -> list[LanguageSpan]:
        """The language of each chunk (its first 30 s), one of ``candidates`` when given."""
        if self._model is None:
            raise RuntimeError("the Whisper model is not loaded")
        model, spans = self._model, []
        for i, chunk in enumerate(chunks):
            ctx.check()
            pcm = recognition_audio.read_pcm(
                audio.path, chunk.start_ms, min(chunk.end_ms, chunk.start_ms + MAX_CHUNK_MS)
            )
            with self._turn, out_of_memory_as_exhausted("identifying the language"):
                found = model.languages(pcm)
            spans.append(_span(chunk, found, tuple(candidates or ()), self._languages))
            ctx.report((i + 1) / len(chunks))
        return spans

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: StageContext
    ) -> Iterator[RecognizedChunk]:
        if self._model is None:
            raise RuntimeError("the Whisper model is not loaded")
        if not chunks:
            return
        model = self._model
        detected = self._language_of(model, audio, chunks, options) if any(c.language is None for c in chunks) else None
        groups: dict[str, list[Chunk]] = {}
        for chunk in chunks:
            groups.setdefault(chunk.language or detected or "en", []).append(chunk)
        size = batching.effective_size(options.batch_size, self.batch_size or DEFAULT_BATCH_SIZE)
        for language, own in groups.items():
            for batch in batching.by_length(own, size):
                ctx.check()
                pcms = [recognition_audio.read_pcm(audio.path, c.start_ms, c.end_ms) for c in batch]
                with self._turn, out_of_memory_as_exhausted("recognising", batch_size=len(batch)):
                    texts = model.transcribe(pcms, language)
                for chunk, text in zip(batch, texts, strict=True):
                    yield _chunk_result(chunk, text, language)

    def transcribe_pcm(self, pcm: Any, language: str | None) -> tuple[str, str]:
        """Up to one window (30 s) of samples held in memory, for the realtime worker, which
        never writes audio to disk. Returns the text and its language: ``language``, or the
        one Whisper detects on these samples (among the model's own languages)."""
        if self._model is None:
            raise RuntimeError("the Whisper model is not loaded")
        model = self._model
        if language is None:
            with self._turn, out_of_memory_as_exhausted("detecting the language"):
                found = model.languages(pcm)
            language = _best_language(found, (), self._languages)
        with self._turn, out_of_memory_as_exhausted("recognising"):
            [text] = model.transcribe([pcm], language)
        return _SPACES.sub(" ", text).strip(), language

    def _language_of(
        self, model: WhisperBackend, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions
    ) -> str:
        """The detected language, once per audio file (the first call's chunks decide)."""
        identity = _identity(audio)
        if self._detected_for is None or self._detected_for[0] != identity:
            self._detected_for = (identity, self._detected(model, audio, chunks, options))
        return self._detected_for[1]

    def _detected(
        self, model: WhisperBackend, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions
    ) -> str:
        """The language of the first 30 s of speech (the chunks' audio, in time order)."""
        import numpy as np

        pieces, total = [], 0
        for chunk in sorted(chunks, key=lambda c: c.start_ms):
            end_ms = min(chunk.end_ms, chunk.start_ms + (_WINDOW_SAMPLES - total) // 16)
            pieces.append(recognition_audio.read_pcm(audio.path, chunk.start_ms, end_ms))
            total += len(pieces[-1])
            if total >= _WINDOW_SAMPLES:
                break
        pcm = np.concatenate(pieces) if pieces else recognition_audio.read_pcm(audio.path, 0, MAX_CHUNK_MS)
        with self._turn, out_of_memory_as_exhausted("detecting the language"):
            found = model.languages(pcm)
        return _best_language(found, options.candidates, self._languages)


def _best_language(found: Sequence[tuple[str, float]], candidates: Sequence[str], own: Sequence[str]) -> str:
    """The best-scored language of ``found`` (best first) among the request's
    ``candidates`` and the model's ``own`` languages (each when given). Nothing allowed
    scored: the model's first language; a model of every language: the first candidate,
    else the best score."""
    allowed = [code for code, _ in found if not candidates or code in candidates]
    if own:
        allowed = [code for code in allowed if code in own] or [own[0]]
    return allowed[0] if allowed else (candidates[0] if candidates else found[0][0])


def _span(
    chunk: Chunk, found: Sequence[tuple[str, float]], candidates: tuple[str, ...], own: tuple[str, ...]
) -> LanguageSpan:
    """The chunk's answer: the allowed scores, best first, renormalised over themselves."""
    kept = [
        (code, max(p, 0.0)) for code, p in found if (not candidates or code in candidates) and (not own or code in own)
    ]
    if not kept:  # nothing allowed was scored: the first allowed language, unsure
        allowed = candidates or own or tuple(code for code, _ in found[:1])
        if not allowed:
            raise RuntimeError("the model scored no language")
        fallback = allowed[0]
        kept = [(fallback, 0.0)]
    kept.sort(key=lambda item: -item[1])
    total = sum(p for _, p in kept)
    scores = tuple(LanguageScore(code, round(p / total, 4) if total > 0 else 0.0) for code, p in kept[:SPAN_SCORES])
    return LanguageSpan(
        chunk_index=chunk.index,
        start_ms=chunk.start_ms,
        end_ms=chunk.end_ms,
        language=scores[0].language,
        confidence=scores[0].confidence,
        scores=scores,
    )


def _identity(audio: AudioRef) -> tuple[str, int, int]:
    """The audio file as it is now: path, size and modification time."""
    stat = os.stat(audio.path)
    return (str(audio.path), stat.st_size, stat.st_mtime_ns)


def _chunk_result(chunk: Chunk, text: str, language: str) -> RecognizedChunk:
    clean = _SPACES.sub(" ", text).strip()
    if not clean:
        return RecognizedChunk(chunk_index=chunk.index, language=language)
    segment = RecSegment(
        chunk_index=chunk.index, start_ms=chunk.start_ms, end_ms=chunk.end_ms, text=clean, language=language
    )
    return RecognizedChunk(chunk_index=chunk.index, language=language, segments=(segment,))
