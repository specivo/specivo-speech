"""How the runner calls each stage's adapters: one function per stage, over its routes.

A route is one adapter serving part of a stage: the chunks routed to a recogniser (by
their language), the segments of one language for an aligner or punctuator. A driver
runs every route of its stage and returns the stage's whole output (a tuple of the
stage's output type). It may keep what survives a failed try in ``carry`` (the
recognition keeps the chunks already recognised, so the next try asks only for the
missing ones).

With several recognition routes (a job whose languages go to different recognisers),
each route's model is loaded when its turn comes (``Route.load``), so the recognisers
take turns in memory: all chunks of one recogniser in one pass, then the next.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from specivo_speech.pipeline import languages
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry.catalogue import primary
from specivo_speech.stages.errors import ResourceExhausted, StageStopped
from specivo_speech.stages.protocols import StageContext
from specivo_speech.stages.types import (
    Chunk,
    DiarizeOptions,
    LanguageIdOptions,
    RecognizedChunk,
    RecognizeOptions,
    RecSegment,
    StageName,
    VadOptions,
)


@dataclass(frozen=True)
class Route:
    """``adapter`` serves this part of the stage. ``model_id`` is what it was routed by.

    ``language`` (alignment, punctuation) or ``languages`` (recognition): the segments or
    chunks in that language go to this route; a route without takes those no other
    route of the stage claims (each language on its own). ``chunks`` (recognition): the
    chunk indexes it may get, None for all. ``load`` makes its model ready; the runner
    calls it before the stage's time is taken when the stage has one route, and the
    recognition driver before each route's turn when it has several."""

    adapter: Any
    model_id: str | None = None
    language: str | None = None
    chunks: tuple[int, ...] | None = None
    load: Callable[[], None] | None = None
    languages: tuple[str, ...] | None = None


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
    """Every chunk (``per_chunk``), or the whole-file samples (``languages.samples``)."""
    opts: LanguageIdOptions = options or LanguageIdOptions()
    given = list(state.chunks) if opts.per_chunk else list(languages.samples(state.chunks))
    spans = []
    for route in routes:
        wanted = [c for c in given if route.chunks is None or c.index in route.chunks]
        if wanted:
            spans.extend(route.adapter.identify(state.audio, wanted, opts.candidates or None, ctx=ctx))
    return tuple(sorted(spans, key=lambda s: s.chunk_index))


def _recognition(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
    opts: RecognizeOptions = options or RecognizeOptions()
    if carry.batch_size is not None:
        opts = replace(opts, batch_size=carry.batch_size)
    claimed = _claimed(routes)
    for route in routes:
        missing = [c for c in _chunks(state, route, claimed) if c.index not in carry.recognized]
        if not missing:
            continue
        if len(routes) > 1 and route.load is not None:
            _load(route)  # several recognisers take turns: each loads when its chunks come
            ctx.check()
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


class RouteLoadFailed(Exception):
    """A route's model failed to load inside a stage (recognisers taking turns). The
    runner ends the attempt with ``error``, as for a model that fails to load before the
    stage: not a failure of the stage."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


def _load(route: Route) -> None:
    assert route.load is not None
    try:
        route.load()
    except StageStopped:
        raise
    except Exception as exc:
        raise RouteLoadFailed(exc) from exc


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
    """Alignment and punctuation: each route gets the segments of its language (a route
    without one: the segments no other route claims, one language at a time) and must
    return as many, in the same order."""

    def drive(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
        segments = list(state.segments or ())
        claimed = {r.language for r in routes if r.language is not None}
        for route in routes:
            for language, positions in _groups(route, segments, claimed).items():
                given = [segments[i] for i in positions]
                changed = list(call(route.adapter, state, given, language, ctx))
                if len(changed) != len(given):
                    raise AdapterContractError(f"the adapter returned {len(changed)} segments for {len(given)}")
                for i, segment in zip(positions, changed, strict=True):
                    segments[i] = segment
        return tuple(segments)

    return drive


def _groups(route: Route, segments: Sequence[RecSegment], claimed: set[str]) -> dict[str, list[int]]:
    """The positions of the route's segments, by language."""
    groups: dict[str, list[int]] = {}
    for i, segment in enumerate(segments):
        if route.language is not None:
            if segment.language == route.language:
                groups.setdefault(route.language, []).append(i)
        elif segment.language not in claimed:
            groups.setdefault(segment.language or "", []).append(i)
    return groups


def _diarization(routes: Sequence[Route], options: Any, state: PipelineState, ctx: StageContext, carry: Carry) -> tuple:
    turns = [t for route in routes for t in route.adapter.diarize(state.audio, options or DiarizeOptions(), ctx=ctx)]
    return tuple(sorted(turns, key=lambda t: t.start_ms))


def _claimed(routes: Sequence[Route]) -> frozenset[str]:
    return frozenset(lang for r in routes for lang in r.languages or ())


def _takes(route: Route, chunk: Chunk, claimed: frozenset[str]) -> bool:
    """The chunk's language is the route's (or, for a route without languages, no other
    route's). A chunk of no known language goes to the route without languages."""
    language = chunk.language
    if route.languages is None:
        return language is None or (language not in claimed and primary(language) not in claimed)
    return language is not None and (language in route.languages or primary(language) in route.languages)


def _chunks(state: PipelineState, route: Route, claimed: frozenset[str] = frozenset()) -> list[Chunk]:
    wanted = None if route.chunks is None else set(route.chunks)
    return [c for c in state.chunks if (wanted is None or c.index in wanted) and _takes(route, c, claimed)]


def halve_batch(carry: Carry, options: Any, exhausted: ResourceExhausted) -> None:
    """After running out of device memory: half the batch in use for the next try, down
    to 1. The batch in use is the one the error names (the recogniser's own size, capped
    by the worker's setting), else the one this stage last asked for. When neither is
    known (the work that ran out was not batched) the batch stays as it is."""
    current = exhausted.batch_size or carry.batch_size or getattr(options, "batch_size", None)
    if current is not None:
        carry.batch_size = max(1, current // 2)


DRIVERS: dict[StageName, Driver] = {
    StageName.VAD: _vad,
    StageName.LANGUAGE_ID: _language_id,
    StageName.RECOGNITION: _recognition,
    StageName.ALIGNMENT: _per_language(_align),
    StageName.DIARIZATION: _diarization,
    StageName.PUNCTUATION: _per_language(_restore),
}
