"""A model pool with fake stage adapters (no model, no ML library), for worker tests.

The voice activity adapter finds speech over the whole file; the recogniser gives
"Good morning." for each chunk (and times its words itself unless ``native_words`` is
off); the aligner times its two words. ``loading`` and
``transcribing`` are set while the recogniser loads and recognises; ``hold_load`` /
``hold_transcribe`` (when given) must be set to let them end; ``fail`` is raised by the
recognition.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from specivo_speech.stages.types import (
    AdapterInfo,
    AudioRef,
    Chunk,
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
    Region,
    Turn,
    VadOptions,
    Word,
)


class FakeVad:
    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-vad", library="fake")

    def detect(self, audio: AudioRef, options: VadOptions, *, ctx: Any) -> list[Region]:
        return [Region(0, audio.duration_ms)] if audio.duration_ms > 0 else []


class FakeRecognizer:
    def __init__(self, host: FakeHost) -> None:
        self.host = host

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-recognizer", library="fake")

    def capabilities(self) -> RecognizerCapabilities:
        return RecognizerCapabilities(max_chunk_ms=30_000, native_word_timings=self.host.native_words)

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: Any
    ) -> Iterator[RecognizedChunk]:
        host = self.host
        ctx.check()  # one batch: a safe point before it, as a real recogniser has
        host.transcriptions += 1
        host.transcribing.set()
        if host.hold_transcribe is not None:
            host.hold_transcribe.wait(10)
        if host.transcribe_secs:
            time.sleep(host.transcribe_secs)
        if host.fail is not None:
            raise host.fail
        if host.expect_bytes is not None:
            assert Path(audio.path).read_bytes() == host.expect_bytes
        for chunk in chunks:
            segment = RecSegment(chunk.index, chunk.start_ms, chunk.start_ms + 1500, "Good morning.", language="en")
            yield RecognizedChunk(chunk.index, "en", (segment,))


class FakeAligner:
    def preload(self) -> None:
        pass

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-aligner", library="fake")

    def align(self, audio: AudioRef, segments: Sequence[RecSegment], language: str, *, ctx: Any) -> list[RecSegment]:
        out = []
        for s in segments:
            words = (Word("Good", s.start_ms, s.start_ms + 500, 0.9), Word("morning.", s.start_ms + 600, s.end_ms, 0.8))
            out.append(replace(s, words=words, word_source="aligned"))
        return out


class FakeDiarizer:
    """One speaker over the whole file."""

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-diarizer", library="fake")

    def diarize(self, audio: AudioRef, options: Any, *, ctx: Any) -> list[Turn]:
        return [Turn(0, audio.duration_ms, "S1")] if audio.duration_ms > 0 else []


class FakeHost:
    def __init__(
        self,
        fail: BaseException | None = None,
        hold_load: threading.Event | None = None,
        hold_transcribe: threading.Event | None = None,
        expect_bytes: bytes | None = b"spoken words",
        transcribe_secs: float = 0.0,
        native_words: bool = True,
        installed: Sequence[str] = ("whisper-small", "silero-vad-v6"),
        **_: Any,
    ) -> None:
        self.fail = fail
        self.device, self.compute_type = "cpu", "int8"
        self.loaded: str | None = None
        self.released = 0
        self.hold_load, self.hold_transcribe = hold_load, hold_transcribe
        self.loading, self.transcribing = threading.Event(), threading.Event()
        self.transcriptions = 0
        self.expect_bytes = expect_bytes
        self.transcribe_secs = transcribe_secs
        self.native_words = native_words
        self.installed = list(installed)
        self.aligner_models: dict[str, str] | None = None
        self.expected: list[str] = []
        self.warm: tuple[str, ...] = ()
        self._adapters: dict[str, Any] = {
            "vad": FakeVad(),
            "recognizer": FakeRecognizer(self),
            "aligner": FakeAligner(),
            "diarizer": FakeDiarizer(),
        }

    def expect(self, model_ids: Any) -> None:
        self.expected = list(model_ids)

    def job_done(self) -> None:
        self.expected = []

    def adapter(self, kind: str, model_id: str | None = None) -> Any:
        return self._adapters[kind]

    def recognizer_capabilities(self, model_id: str) -> RecognizerCapabilities:
        # One fake recogniser for every model: no catalogue window applies.
        return self._adapters["recognizer"].capabilities()

    def load(self, kind: str, model_id: str | None = None) -> None:
        if kind != "recognizer":
            return
        self.loading.set()
        if self.hold_load is not None:
            assert self.hold_load.wait(10)
        self.loaded = model_id

    def aligner(self, models: Mapping[str, str], *, skip_uncovered: bool = False) -> Any:
        self.aligner_models = dict(models)
        self.skip_uncovered = skip_uncovered
        return self._adapters["aligner"]

    def loadable(self) -> list[str]:
        return list(self.installed)

    def warn_left_out(self) -> None:
        """Every fake model fits."""

    def loadable_entries(self) -> list[Any]:
        from specivo_speech.registry import catalogue

        found = [catalogue.cached().get(model_id) for model_id in self.installed]
        return [entry for entry in found if entry is not None]

    def prime_metrics(self, entries: list[Any]) -> None:
        """The model pool's own series: nothing to prime for fake models."""

    def loaded_ids(self) -> list[str]:
        return [self.loaded] if self.loaded else []

    def unload_idle(self, idle_secs: float) -> list[str]:
        """Everything counts as idle here."""
        if not self.loaded or idle_secs <= 0:
            return []
        gone, self.loaded = [self.loaded], None
        self.released += 1
        return gone
