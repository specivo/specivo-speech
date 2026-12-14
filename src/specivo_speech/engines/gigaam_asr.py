"""``gigaam``: recognition with GigaAM (Russian), import-guarded on the ``gigaam`` package.

A v4 model with two heads gives, per piece of audio, punctuated text (``e2e``) and plain
lower-case text (``raw``), each with words that carry their times. The adapter takes
the core's chunks (at most ``MAX_CHUNK_MS`` each, cut at pauses), runs them through the
model in batches sorted by length (``engines.batching``), and maps each chunk to one
segment per sentence of its punctuated text: ``start``/``end`` from its first and last
word, ``text`` punctuated, ``text_raw`` the plain words whose middle falls inside the
sentence, ``words`` nested (native times). ``assemble`` joins a sentence that crosses a
chunk boundary.

The package's own audio loader starts ffmpeg; the adapter never calls it. It reads the
recognition audio with soundfile (``recognition_audio.read_pcm``) and gives the model
tensors (``forward`` and ``_decode``, the steps of the package's ``transcribe``).
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from specivo_speech.core import models_dir
from specivo_speech.core.settings import EngineSettings, load_engine_settings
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
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
    Word,
)

SAMPLE_RATE = 16000
# The longest chunk: the package's short form takes up to 30 s; stay below it.
MAX_CHUNK_MS = 25_000
# A sentence that never meets a full stop is closed after this long.
MAX_SENTENCE_SECS = 30.0
# The CPU batch, measured on an Apple M-series Mac with a 5-minute excerpt (2026-12-02):
# the package's batch of 16 was many times slower than 4. A setting (GIGAAM_BATCH_SIZE)
# because another CPU may behave differently. Torch's threads are the process's
# (TORCH_NUM_THREADS, applied when the worker starts); the adapter never changes them.
DEFAULT_BATCH_SIZE = 4

_SENTENCE_END_RE = re.compile(r"[.!?…]+[»\"”’)\]]*$")


@dataclass
class _W:
    """A word in seconds, as the package gives it."""

    text: str
    start: float
    end: float


# One piece of audio's result: ``{head: (text, words)}``; heads ``e2e`` and ``raw`` for
# a v4 model with two heads, ``""`` for a single-head model.
Heads = dict[str, tuple[str, list[_W]]]


class GigaAMBackend(Protocol):
    """The loaded model: results for a batch of 16 kHz mono float32 pieces."""

    def recognize(self, pcms: Sequence[Any], word_timestamps: bool) -> list[Heads]: ...


@dataclass
class _Model:
    model: Any
    device: str

    def recognize(self, pcms: Sequence[Any], word_timestamps: bool) -> list[Heads]:
        import torch

        lengths = [len(p) for p in pcms]
        batch = torch.zeros((len(pcms), max(lengths)), dtype=torch.float32)
        for i, p in enumerate(pcms):
            batch[i, : lengths[i]] = torch.as_tensor(p, dtype=torch.float32)
        wav = batch.to(self.device)
        wav_lens = torch.tensor(lengths, device=self.device)
        with torch.inference_mode():
            encoded, encoded_len = self.model.forward(wav, wav_lens)
            decoded = self.model._decode(encoded, encoded_len, wav_lens, word_timestamps)
        heads = decoded if isinstance(decoded, dict) else {"": decoded}
        out: list[Heads] = [{} for _ in pcms]
        for name, items in heads.items():
            for k, (text, words) in enumerate(items):
                out[k][name] = (text, [_W(w.text, float(w.start), float(w.end)) for w in words or []])
        return out


def checkpoint_name(model: ModelEntry) -> str:
    """The package's model name, which is also the checkpoint's file name (``<name>.ckpt``)."""
    return str(model.options.get("checkpoint", "v4_ctc"))


def checkpoint_dir(model: ModelEntry, settings: EngineSettings) -> str:
    """Where GigaAM's checkpoint is: ``MODELS_DIR/<id>/``, installed by ``models install``
    (not the package's ``~/.cache/gigaam``). A model that is not installed fails here,
    before the package would try to download it."""
    return str(installed.require(model, settings.models_dir))


def _load_backend(model: ModelEntry, device: str) -> GigaAMBackend:
    import gigaam  # import-guarded: only reached when the package exists
    import torch

    torch_device = "cuda" if device == "cuda" and torch.cuda.is_available() else "cpu"
    return _load_model(gigaam.load_model, model, torch_device)


def _load_model(load_model: Any, model: ModelEntry, torch_device: str) -> GigaAMBackend:
    """Apart from the import, whose frames stay alive (see ``engines.whisper._load_backend``)."""
    settings = load_engine_settings()
    root = checkpoint_dir(model, settings)
    with models_dir.loading(f"GigaAM model {model.id}", model.id, settings):
        loaded = load_model(checkpoint_name(model), device=torch_device, download_root=root)
    return _Model(loaded, torch_device)


@dataclass
class GigaAMRecognizer:
    """``Recognizer`` (native word times, punctuated and plain text). ``backend`` loads
    the model (a fake in tests)."""

    backend: Callable[[ModelEntry, str], GigaAMBackend] = _load_backend
    batch_size: int | None = None
    _model: GigaAMBackend | None = None
    _languages: tuple[str, ...] = ("ru",)
    # Held around each call of the model (``engines.turns``).
    _turn: FairLock = field(default_factory=FairLock)

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="gigaam", library="gigaam", version=library_version("gigaam"))

    def capabilities(self) -> RecognizerCapabilities:
        return RecognizerCapabilities(
            native_word_timings=True,
            punctuates=True,
            detects_language=False,
            max_chunk_ms=MAX_CHUNK_MS,
            languages=self._languages,
        )

    def load(self, model: ModelEntry | None, device: str = "cpu", compute_type: str = "") -> None:
        if model is None:
            raise ValueError("a GigaAM recogniser loads a catalogue entry")
        if self.batch_size is None:
            configured = load_engine_settings().gigaam_batch_size
            self.batch_size = configured if configured is not None else DEFAULT_BATCH_SIZE
        self._languages = model.languages
        self._model = self.backend(model, device)

    def unload(self) -> None:
        self._model = None
        free_device_memory()

    def _loaded(self) -> GigaAMBackend:
        if self._model is None:
            raise RuntimeError("the GigaAM model is not loaded")
        return self._model

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: StageContext
    ) -> Iterator[RecognizedChunk]:
        model = self._loaded()
        size = batching.effective_size(options.batch_size, self.batch_size or DEFAULT_BATCH_SIZE)
        for batch in batching.by_length(chunks, size):
            ctx.check()
            pieces = [recognition_audio.read_pcm(audio.path, c.start_ms, c.end_ms) for c in batch]
            with self._turn, out_of_memory_as_exhausted("recognising", batch_size=len(batch)):
                results = model.recognize(pieces, True)
            for chunk, heads in zip(batch, results, strict=True):
                yield _chunk_result(chunk, heads, chunk.language or self._languages[0])

    def recognize_heads(self, pcm: Any, word_timestamps: bool = False) -> Heads:
        """Up to one model window (about 25 s) of samples held in memory, for the realtime
        worker, which never writes audio to disk."""
        model = self._loaded()
        with self._turn:
            return model.recognize([pcm], word_timestamps)[0]


def _chunk_result(chunk: Chunk, heads: Heads, language: str) -> RecognizedChunk:
    offset = chunk.start_ms / 1000
    e2e = _shifted(heads.get("e2e") or heads.get(""), offset)
    raw = _shifted(heads.get("raw"), offset) if "raw" in heads else None
    segments = tuple(_segment(chunk.index, s, language) for s in words_to_sentences(e2e, raw))
    return RecognizedChunk(chunk_index=chunk.index, language=language, segments=segments)


def _shifted(head: tuple[str, list[_W]] | None, offset: float) -> list[_W]:
    if head is None:
        return []
    return [_W(w.text, w.start + offset, w.end + offset) for w in head[1]]


def _ms(seconds: float) -> int:
    return max(0, round(seconds * 1000))


def _segment(chunk_index: int, sentence: dict[str, Any], language: str) -> RecSegment:
    words = tuple(Word(w=w["w"], start_ms=_ms(w["start"]), end_ms=_ms(w["end"])) for w in sentence["words"])
    return RecSegment(
        chunk_index=chunk_index,
        start_ms=_ms(sentence["start"]),
        end_ms=_ms(sentence["end"]),
        text=sentence["text"],
        text_raw=sentence["text_raw"],
        language=language,
        words=words,
        word_source="native",
    )


def words_to_sentences(words: list[_W] | None, raw_words: list[_W] | None = None) -> list[dict]:
    """Group punctuated words into sentence segments, attaching plain words by time.

    A sentence ends at a word ending in ``.``, ``!``, ``?`` or ``…`` (closing quotes
    allowed), or when it would grow beyond MAX_SENTENCE_SECS. Each plain word goes to
    the sentence whose time span contains its midpoint (or the nearest one before it).
    """
    if not words:
        return []
    groups: list[list[_W]] = []
    current: list[_W] = []
    for w in words:
        if current and w.end - current[0].start > MAX_SENTENCE_SECS:
            groups.append(current)
            current = []
        current.append(w)
        if _SENTENCE_END_RE.search(w.text):
            groups.append(current)
            current = []
    if current:
        groups.append(current)

    raw_by_group: list[list[str]] = [[] for _ in groups]
    if raw_words:
        starts = [g[0].start for g in groups]
        for rw in raw_words:
            mid = (rw.start + rw.end) / 2
            idx = max(0, bisect.bisect_right(starts, mid) - 1)
            raw_by_group[idx].append(rw.text)

    return [
        {
            "start": round(g[0].start, 3),
            "end": round(g[-1].end, 3),
            "text": " ".join(w.text for w in g).strip(),
            "text_raw": " ".join(raw).strip() if raw_words is not None else None,
            "words": [{"w": w.text, "start": round(w.start, 3), "end": round(w.end, 3)} for w in g],
        }
        for g, raw in zip(groups, raw_by_group, strict=False)
    ]
