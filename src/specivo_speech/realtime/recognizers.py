"""The pinned models' recognisers: the stage adapters of ``engines``, held by the model pool,
on audio in memory.

The realtime worker loads its pinned models through ``engines.pool.ModelPool`` (as warm
models: loaded at start, never unloaded, checked against the memory budget), so it uses the
same adapters and the same catalogue entries as the batch daemon. Each adapter has an
in-memory entry point (``GigaAMRecognizer.recognize_heads``,
``WhisperRecognizer.transcribe_pcm``); the functions below turn its answer into a
``Recognition``. An adapter without one cannot be pinned (``ValueError`` at start).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np

from specivo_speech.engines.pool import ModelDoesNotFit, ModelPool
from specivo_speech.realtime.gate import Busy
from specivo_speech.realtime.service import Recognition, Word
from specivo_speech.registry.catalogue import ModelEntry, primary


def _gigaam(adapter: Any, pcm: np.ndarray, word_timestamps: bool, language: str | None) -> Recognition:
    heads = adapter.recognize_heads(pcm, word_timestamps)
    e2e_text, e2e_words = heads.get("e2e") or heads.get("") or ("", [])
    raw_text, raw_words = heads.get("raw") or (e2e_text.lower(), e2e_words)
    return Recognition(
        text=e2e_text.strip(),
        text_raw=raw_text.strip(),
        words=[Word(w.text, w.start, w.end) for w in e2e_words],
        words_raw=[Word(w.text, w.start, w.end) for w in raw_words],
        language=language,
    )


def _whisper(adapter: Any, pcm: np.ndarray, word_timestamps: bool, language: str | None) -> Recognition:
    # Whisper's tokenizer knows primary subtags only (pt, not pt-BR).
    text, found = adapter.transcribe_pcm(pcm, primary(language) if language else None)
    return Recognition(text=text, text_raw=None, language=language or found)


# The in-memory recognition of each catalogue ``adapter`` the realtime worker can pin.
CONVERTERS: dict[str, Callable[[Any, np.ndarray, bool, str | None], Recognition]] = {
    "gigaam": _gigaam,
    "faster-whisper": _whisper,
}


class PooledRecognizer:
    """``Recognizer`` of one pinned model: its adapter from the pool, on audio in memory."""

    def __init__(self, pool: ModelPool, entry: ModelEntry) -> None:
        convert = CONVERTERS.get(entry.adapter)
        if convert is None:
            raise ValueError(f"model '{entry.id}': no realtime recognition for adapter '{entry.adapter}'")
        self.model_id = entry.id
        self._pool = pool
        self._convert = convert
        # Made once (not loaded): the request path does not take the pool's lock.
        self._adapter = pool.adapter("recognizer", entry.id)

    def load(self) -> None:
        """Loaded already as a warm model of the pool; loads it when it is not."""
        self._pool.load("recognizer", self.model_id)

    def recognize(self, pcm: np.ndarray, word_timestamps: bool, language: str | None = None) -> Recognition:
        return self._convert(self._adapter, pcm, word_timestamps, language)


class SharedRecognizer(PooledRecognizer):
    """A model of the pool the batch worker of this process uses too (the local profile): held
    loaded for each call, loaded by the first one when it is not. ``Busy`` while the running
    job's models leave no room for it."""

    def recognize(self, pcm: np.ndarray, word_timestamps: bool, language: str | None = None) -> Recognition:
        try:
            with self._pool.using("recognizer", self.model_id) as adapter:
                return self._convert(adapter, pcm, word_timestamps, language)
        except ModelDoesNotFit as exc:
            raise Busy(str(exc)) from exc
