"""How the runner calls each stage's adapters: one function per stage, over its routes.

A route is one adapter serving part of a stage: the chunks routed to a recogniser, the
segments of one language for an aligner or punctuator. A driver runs every route of its
stage and returns the stage's whole output (a tuple of the stage's output type). It may
keep what survives a failed try in ``carry`` (the recognition keeps the chunks already
recognised, so the next try asks only for the missing ones).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages.protocols import StageContext
from specivo_speech.stages.types import (
    Chunk,
    DiarizeOptions,
    RecognizedChunk,
    RecognizeOptions,
    RecSegment,
    StageName,
    VadOptions,
)

# The batch size a halving starts from when the adapter's own default is used.
DEFAULT_BATCH_SIZE = 16


@dataclass(frozen=True)
class Route:
    """``adapter`` serves this part of the stage. ``model_id`` and ``language`` are what
    it was routed by; ``chunks`` (recognition) the chunk indexes it gets, None for all.
    ``load`` makes its model ready and runs before the stage's time is taken."""

    adapter: Any
    model_id: str | None = None
    language: str | None = None
    chunks: tuple[int, ...] | None = None
    load: Callable[[], None] | None = None


@dataclass
class Carry:
    """What one stage run keeps between its tries."""

    recognized: dict[int, RecognizedChunk] = field(default_factory=dict)
    batch_size: int | None = None


Driver = Callable[[Sequence[Route], Any, PipelineState, StageContext, Carry], tuple[Any, ...]]


class AdapterContractError(RuntimeError):
    """An adapter returned something its protocol rules out (a bug in the adapter)."""


def _vad(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
    found = [r for route in routes for r in route.adapter.detect(state.audio, options or VadOptions(), ctx=ctx)]
    return tuple(sorted(found, key=lambda r: r.start_ms))


def _language_id(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
    spans = []
    for route in routes:
        spans.extend(route.adapter.identify(state.audio, _chunks(state, route), options, ctx=ctx))
    return tuple(sorted(spans, key=lambda s: s.chunk_index))


def _recognition(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
    opts: RecognizeOptions = options or RecognizeOptions()
    if carry.batch_size is not None:
        opts = replace(opts, batch_size=carry.batch_size)
    for route in routes:
        missing = [c for c in _chunks(state, route) if c.index not in carry.recognized]
        if not missing:
            continue
        wanted = {c.index for c in missing}
        results = route.adapter.recognize(state.audio, missing, opts, ctx=ctx)
        try:
            for item in results:
                _check_chunk(item, wanted)
                carry.recognized[item.chunk_index] = item
                ctx.report(len(carry.recognized) / max(len(state.chunks), 1))
        finally:
            close = getattr(results, "close", None)
            if close is not None:
                close()  # a generator's cleanup runs now, also on a stop
        absent = wanted - carry.recognized.keys()
        if absent:
            raise AdapterContractError(f"the recogniser gave no result for chunks {sorted(absent)}")
    return tuple(carry.recognized[i] for i in sorted(carry.recognized))


def _check_chunk(item: RecognizedChunk, wanted: set[int]) -> None:
    if item.chunk_index not in wanted:
        raise AdapterContractError(f"the recogniser answered for chunk {item.chunk_index}, which it was not given")
    if any(s.chunk_index != item.chunk_index for s in item.segments):
        raise AdapterContractError("a segment's chunk index differs from its chunk's")


PerLanguageCall = Callable[[Any, PipelineState, list[RecSegment], str, StageContext], Sequence[RecSegment]]


def _align(adapter: Any, state: PipelineState, given: list[RecSegment], language: str, ctx: StageContext) -> Any:
    return adapter.align(state.audio, given, language, ctx=ctx)


def _restore(adapter: Any, state: PipelineState, given: list[RecSegment], language: str, ctx: StageContext) -> Any:
    return adapter.restore(given, language, ctx=ctx)


def _per_language(call: PerLanguageCall) -> Driver:
    """Alignment and punctuation: each route gets the segments of its language (all
    segments for a route without one) and must return as many, in the same order."""

    def drive(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
        segments = list(state.segments or ())
        for route in routes:
            positions = [i for i, s in enumerate(segments) if route.language is None or s.language == route.language]
            if not positions:
                continue
            given = [segments[i] for i in positions]
            language = route.language or given[0].language or ""
            changed = list(call(route.adapter, state, given, language, ctx))
            if len(changed) != len(given):
                raise AdapterContractError(f"the adapter returned {len(changed)} segments for {len(given)}")
            for i, segment in zip(positions, changed, strict=True):
                segments[i] = segment
        return tuple(segments)

    return drive


def _diarization(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
    turns = [t for route in routes for t in route.adapter.diarize(state.audio, options or DiarizeOptions(), ctx=ctx)]
    return tuple(sorted(turns, key=lambda t: t.start_ms))


def _chunks(state: PipelineState, route: Route) -> list[Chunk]:
    if route.chunks is None:
        return list(state.chunks)
    wanted = set(route.chunks)
    return [c for c in state.chunks if c.index in wanted]


def halve_batch(carry: Carry, options: Any) -> None:
    """After running out of device memory: half the batch size for the next try."""
    current = carry.batch_size or getattr(options, "batch_size", None) or DEFAULT_BATCH_SIZE
    carry.batch_size = max(1, current // 2)


DRIVERS: dict[StageName, Driver] = {
    StageName.VAD: _vad,
    StageName.LANGUAGE_ID: _language_id,
    StageName.RECOGNITION: _recognition,
    StageName.ALIGNMENT: _per_language(_align),
    StageName.DIARIZATION: _diarization,
    StageName.PUNCTUATION: _per_language(_restore),
}
