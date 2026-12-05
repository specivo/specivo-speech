"""The chunk planner: one voice activity pass becomes the chunks every recogniser gets.

1. The regions are clamped to the audio, sorted, and merged where they overlap.
2. A region longer than the recogniser's ``max_chunk_ms`` (speech with no pause in it) is
   cut at the quietest point of its smoothed frame energy near each limit
   (``windowing.cut_points``, the method of the realtime path). Every piece but the last
   ends at such a forced cut.
3. The pieces are joined, in time order, into chunks no longer than ``max_chunk_ms``
   (``join_ms`` when set: a recording whose language is detected per chunk is cut finer,
   so a change of language falls between chunks more often). A chunk boundary is always
   in a pause between two regions, or at a forced cut; a chunk that ends at a forced cut
   has ``forced_cut`` set.

Chunks never overlap and their indexes follow time. The silence between two chunks is
not recognised. Recognisers batch the chunks by length (``engines.batching``); the
results are put back in time order by the pipeline state, and ``assemble`` clamps them
to their chunks.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace

import numpy as np

from specivo_speech.pipeline import windowing
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry.catalogue import MIN_CHUNK_MS
from specivo_speech.stages.types import Chunk, Region

# 16 kHz mono float32 samples of the prepared audio between two times (milliseconds).
SpanReader = Callable[[int, int], np.ndarray]

# A forced cut may move this far around its aim to find a quiet point (as the realtime path).
DEFAULT_SEARCH_MS = 6000
# Forced cuts aim this much below the limit, so a rounded cut never makes a chunk too long.
_CUT_MARGIN_MS = 10


@dataclass(frozen=True)
class ChunkPolicy:
    """How chunks are cut for one recogniser: its longest chunk, and the language the
    chunks are routed to (None: detected later). ``join_ms``: pieces are joined only up
    to this length (None: ``max_chunk_ms``); a longer piece is still one chunk."""

    max_chunk_ms: int
    language: str | None = None
    search_ms: int = DEFAULT_SEARCH_MS
    join_ms: int | None = None

    def __post_init__(self) -> None:
        if self.max_chunk_ms < MIN_CHUNK_MS:
            raise ValueError("max_chunk_ms must be at least one second")


@dataclass(frozen=True)
class _Piece:
    start_ms: int
    end_ms: int
    forced_cut: bool = False  # it ends inside speech


def plan_chunks(
    regions: Iterable[Region], duration_ms: int, policy: ChunkPolicy, read_span: SpanReader
) -> tuple[Chunk, ...]:
    """The chunks for ``regions`` of audio ``duration_ms`` long (see the module docstring).
    ``read_span`` gives the samples of a region that must be cut inside speech."""
    spans = _merged(regions, duration_ms)
    pieces = [piece for start, end in spans for piece in _split_long(start, end, policy, read_span)]
    return tuple(
        Chunk(index=i, start_ms=p.start_ms, end_ms=p.end_ms, language=policy.language, forced_cut=p.forced_cut)
        for i, p in enumerate(_joined(pieces, min(policy.join_ms or policy.max_chunk_ms, policy.max_chunk_ms)))
    )


def _merged(regions: Iterable[Region], duration_ms: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for region in sorted(regions, key=lambda r: (r.start_ms, r.end_ms)):
        start, end = max(0, region.start_ms), min(duration_ms, region.end_ms)
        if end <= start:
            continue
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


def _split_long(start: int, end: int, policy: ChunkPolicy, read_span: SpanReader) -> Iterator[_Piece]:
    if end - start <= policy.max_chunk_ms:
        yield _Piece(start, end)
        return
    pcm = read_span(start, end)
    window_secs = (policy.max_chunk_ms - _CUT_MARGIN_MS) / 1000
    cuts = windowing.cut_points(pcm, window_secs, policy.search_ms / 1000, windowing.SAMPLE_RATE)
    bounds = [start, *(start + c * 1000 // windowing.SAMPLE_RATE for c in cuts), end]
    # Samples shorter than the probe said leave a stretch uncut: cut it evenly, so no
    # piece is ever longer than the limit.
    bounds = [x for a, b in itertools.pairwise(bounds) for x in _even_cuts(a, b, policy.max_chunk_ms)] + [end]
    last = len(bounds) - 2
    for i, (a, b) in enumerate(itertools.pairwise(bounds)):
        if b > a:
            yield _Piece(a, b, forced_cut=i < last)


def _even_cuts(start: int, end: int, max_chunk_ms: int) -> list[int]:
    """``start`` and the inner bounds that cut ``[start, end)`` into equal pieces of at
    most ``max_chunk_ms``."""
    parts = max(1, -(-(end - start) // max_chunk_ms))
    return [start + (end - start) * i // parts for i in range(parts)]


def _joined(pieces: Sequence[_Piece], max_chunk_ms: int) -> Iterator[_Piece]:
    current: _Piece | None = None
    for piece in pieces:
        if current is not None and not current.forced_cut and piece.end_ms - current.start_ms <= max_chunk_ms:
            current = _Piece(current.start_ms, piece.end_ms, piece.forced_cut)
            continue
        if current is not None:
            yield current
        current = piece
    if current is not None:
        yield current


@dataclass(frozen=True)
class ChunkPlanner:
    """Runs after the voice activity stage (``PlannedStage.then``): the state's chunks
    from its regions. Its ``repr`` is part of the stage's checkpoint key, so the reader
    is left out of it."""

    policy: ChunkPolicy
    read_span: SpanReader = field(repr=False, compare=False)

    def __call__(self, state: PipelineState) -> PipelineState:
        chunks = plan_chunks(state.regions or (), state.audio.duration_ms, self.policy, self.read_span)
        return replace(state, chunks=chunks)
