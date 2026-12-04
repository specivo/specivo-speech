"""Today's engines behind the ``Recognizer`` protocol, whole.

WhisperX and GigaAM each run recognition, and WhisperX also alignment and diarization,
inside one ``transcribe`` call. Until they are split into stage adapters, each is one
recogniser that accepts the whole file as one chunk: it times words itself and, when
``options.speakers`` is set, labels segments with speakers. The plan then marks
alignment and diarization as done inside recognition (``capabilities``). The model is
loaded by the model manager before the stage is timed (``load``), so the recognition
time stays what it was: the transcription alone.

The mapping from the engine's raw result is lossless for what the transcript reads:
times become whole milliseconds the way ``transcript.assemble.ms`` rounds them, words
without both times are left out (the transcript leaves them out too), segments are put
in time order (stable), and the detected language becomes the chunk's language.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Literal, Protocol

from specivo_speech.registry.model_registry import ModelSpec
from specivo_speech.stages.protocols import StageContext
from specivo_speech.stages.types import (
    AdapterInfo,
    AudioRef,
    Chunk,
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
    Word,
)

_SPACES = re.compile(r"\s+")

# Engines whose words carry the recogniser's own times; the others align them.
_NATIVE_WORD_TIMES = frozenset({"gigaam"})


WordSource = Literal["native", "aligned"]


class EngineHost(Protocol):
    """The model manager as this adapter uses it (it owns the one loaded engine)."""

    def ensure(self, model_id: str) -> ModelSpec: ...

    def transcribe(self, model_id: str, filepath: Any, language: str, diarize_method: str) -> dict: ...


def ms(seconds: object) -> int:
    """Seconds to whole milliseconds, never negative (as the transcript rounds them)."""
    value = float(seconds) if isinstance(seconds, (int, float)) else 0.0
    return max(0, round(value * 1000))


class WholeEngineRecognizer:
    """A whole engine (``spec.engine``) as a recogniser of one chunk: the file."""

    def __init__(self, host: EngineHost, spec: ModelSpec) -> None:
        self._host = host
        self._spec = spec

    def info(self) -> AdapterInfo:
        return AdapterInfo(name=self._spec.engine, library=self._spec.engine)

    def capabilities(self) -> RecognizerCapabilities:
        spec = self._spec
        return RecognizerCapabilities(
            native_word_timings=spec.word_timestamps,
            separates_speakers="pyannote" in spec.diarization,
            punctuates=spec.punctuation,
            detects_language="multi" in spec.languages,
            whole_file_only=True,
            languages=() if "multi" in spec.languages else spec.languages,
        )

    def load(self) -> None:
        """Make the model the loaded one (a no-op when it is)."""
        self._host.ensure(self._spec.id)

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: StageContext
    ) -> Iterator[RecognizedChunk]:
        if len(chunks) != 1:
            raise ValueError("a whole engine takes the file as one chunk")
        (chunk,) = chunks
        diarize = "pyannote" if options.speakers is not None else "none"
        raw = self._host.transcribe(self._spec.id, audio.path, chunk.language or "auto", diarize)
        ctx.report(1.0)
        source = "native" if self._spec.engine in _NATIVE_WORD_TIMES else "aligned"
        yield recognized(raw, chunk.index, source)


def recognized(raw: Mapping[str, Any], chunk_index: int, word_source: WordSource = "aligned") -> RecognizedChunk:
    """An engine's ``{"result": {"segments": [...]}, "detected_language": ...}`` as one
    recognised chunk."""
    detected = raw.get("detected_language")
    language = detected if isinstance(detected, str) and detected and detected != "auto" else None
    found = [s for s in (raw.get("result") or {}).get("segments") or [] if isinstance(s, Mapping)]
    found.sort(key=lambda s: float(s["start"]) if isinstance(s.get("start"), (int, float)) else 0.0)
    return RecognizedChunk(
        chunk_index=chunk_index,
        language=language,
        segments=tuple(_segment(s, chunk_index, language, word_source) for s in found),
    )


def _segment(seg: Mapping[str, Any], chunk_index: int, language: str | None, word_source: WordSource) -> RecSegment:
    text_raw = seg.get("text_raw")
    speaker = seg.get("speaker")
    words = seg.get("words")
    return RecSegment(
        chunk_index=chunk_index,
        start_ms=ms(seg.get("start")),
        end_ms=ms(seg.get("end")),
        text=_SPACES.sub(" ", str(seg.get("text") or "")).strip(),
        text_raw=text_raw if isinstance(text_raw, str) else None,
        language=language,
        words=tuple(_words(words)) if isinstance(words, list) else None,
        word_source=word_source if isinstance(words, list) else None,
        speaker=speaker if isinstance(speaker, str) and speaker else None,
    )


def _words(raw_words: list[Any]) -> Iterator[Word]:
    for w in raw_words:
        if not isinstance(w, Mapping) or w.get("start") is None or w.get("end") is None:
            continue
        conf = w.get("conf", w.get("score"))
        yield Word(
            w=str(w.get("w", w.get("word", ""))).strip(),
            start_ms=ms(w["start"]),
            end_ms=ms(w["end"]),
            conf=min(max(float(conf), 0.0), 1.0) if isinstance(conf, (int, float)) else None,
        )
