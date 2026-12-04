"""The stage protocols: what an adapter implements for each stage.

An adapter is one model family behind one or more of these protocols. Every stage
method takes the ``StageContext`` as the keyword ``ctx``: the adapter reports progress
through it and calls ``ctx.check()`` between batches (it raises ``StageStopped`` when the
worker wants the job to stop). Inputs and outputs are the plain types of
``stages.types``; times are milliseconds on the prepared audio's timeline.

Routing is the caller's: a recogniser gets the chunks routed to it (any subset of the
job's chunks, each with its language), an aligner or punctuator the segments of one
language. So several adapters can serve one stage of one job, one per language or per
group of chunks, and none of them knows about the others.

Rules for adapters (see the pipeline design page):

- import the library inside ``load``, never at module import;
- never read or write the database, never download anything, never log text;
- yield, return or raise only the types and errors of ``stages``.

Model memory (``load``, ``unload``) is the ``Loadable`` protocol. Every adapter of
``engines`` is ``Loadable``; the model host (``engines.host``) loads them, and the model
pool (budgets, eviction) takes that over later.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from specivo_speech.registry.model_registry import ModelSpec
from specivo_speech.stages.types import (
    AdapterInfo,
    AudioRef,
    Chunk,
    DiarizeOptions,
    LanguageSpan,
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
    Region,
    Turn,
    VadOptions,
)

# The catalogue entry a model is loaded from (the code-defined registry until the
# catalogue exists).
ModelEntry = ModelSpec


class StageContext(Protocol):
    """What a running stage may know and do: no tenant data beyond the job's id."""

    @property
    def job_id(self) -> str: ...

    @property
    def deadline(self) -> float | None:
        """``time.monotonic()`` value by which the stage should end; None: no limit."""
        ...

    @property
    def scratch_dir(self) -> Path:
        """A directory of the job's own for temporary files, removed after the job."""
        ...

    def report(self, progress: float) -> None:
        """The stage's own progress, 0 to 1 (cheap; the runner throttles the writes).
        Call it from the thread that called the stage method, never from a thread of
        the adapter's own: the runner's records are not locked."""
        ...

    def cancelled(self) -> bool:
        """True once the worker wants the job to stop."""
        ...

    def check(self) -> None:
        """A safe point: raises ``StageStopped`` once the worker wants the job to stop."""
        ...


class Adapter(Protocol):
    def info(self) -> AdapterInfo: ...


@runtime_checkable
class Loadable(Protocol):
    """An adapter whose model the model pool loads and unloads. ``model`` is the
    recogniser's registry entry; None for a model that has no entry yet (voice activity,
    alignment, diarization, until the catalogue lists them)."""

    def load(self, model: ModelEntry | None, device: str, compute_type: str) -> None: ...

    def unload(self) -> None: ...


class VoiceActivityDetector(Adapter, Protocol):
    def detect(self, audio: AudioRef, options: VadOptions, *, ctx: StageContext) -> list[Region]: ...


class LanguageIdentifier(Adapter, Protocol):
    def identify(
        self, audio: AudioRef, chunks: Sequence[Chunk], candidates: Sequence[str] | None, *, ctx: StageContext
    ) -> list[LanguageSpan]:
        """One span per chunk given, in any order. With ``candidates`` the answer (and
        every score) is one of them. The "chunks" may be sample windows that are not
        the job's chunks (whole-file detection from three samples), with indexes of
        their own."""
        ...


class Recognizer(Adapter, Protocol):
    def capabilities(self) -> RecognizerCapabilities: ...

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: StageContext
    ) -> Iterator[RecognizedChunk]:
        """One item per chunk given, yielded as each chunk finishes (in any order: a
        recogniser may batch chunks by length). Segment times are on the audio's
        timeline; the core clamps them to their chunk.

        Any subset of a job's chunks may be given: after a transient failure the runner
        keeps the chunks already yielded and calls again with only the missing ones.
        The runner may close the iterator early (a stop request), so cleanup belongs in
        ``finally``."""
        ...


class InMemoryRecognizer(Adapter, Protocol):
    """The realtime path: up to one model window of audio held in memory."""

    def recognize_pcm(self, pcm: Any, language: str | None, word_timings: bool) -> RecSegment:
        """``pcm``: float32 samples, 16 kHz mono (a NumPy array)."""
        ...


class Aligner(Adapter, Protocol):
    def align(
        self, audio: AudioRef, segments: Sequence[RecSegment], language: str, *, ctx: StageContext
    ) -> list[RecSegment]:
        """The segments (all in ``language``) in the same number and order, with
        ``words`` filled where the aligner could time them (left None where it could
        not) and ``word_source`` ``aligned``."""
        ...


class Diarizer(Adapter, Protocol):
    def diarize(self, audio: AudioRef, options: DiarizeOptions, *, ctx: StageContext) -> list[Turn]:
        """Turns over the whole file (speakers must be consistent across it)."""
        ...


class Punctuator(Adapter, Protocol):
    def restore(self, segments: Sequence[RecSegment], language: str, *, ctx: StageContext) -> list[RecSegment]:
        """The segments (all in ``language``) in the same number and order, with
        ``text`` punctuated and cased, and ``text_raw`` keeping the plain form."""
        ...


class StreamSession(Protocol):
    def feed(self, pcm: Any) -> list[RecSegment]:
        """Partial segments so far (may be revised by the next call; only ``flush``
        gives final ones)."""
        ...

    def flush(self) -> list[RecSegment]:
        """Final segments for everything fed."""
        ...

    def close(self) -> None: ...


class StreamingRecognizer(Adapter, Protocol):
    def open(self, language: str | None, options: RecognizeOptions) -> StreamSession: ...
