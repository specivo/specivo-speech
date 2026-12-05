"""Batches of chunks sorted by length.

A batch is padded to its longest chunk, so batching in time order wastes much of the
work when short and long chunks alternate (measured with GigaAM on a lecture: 11.9 to
12.4 minutes per audio hour in time order, 5.8 to 6.5 sorted by length, same output).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from specivo_speech.stages.types import Chunk


def effective_size(requested: int | None, configured: int) -> int:
    """The batch a recogniser decodes with: its ``configured`` size (the worker's setting,
    which the model pool reserves decode memory for), or a smaller ``requested`` one (the
    runner's after running out of memory). A larger request is capped, so a decode never
    needs more memory than was reserved."""
    size = max(1, configured)
    return size if requested is None else max(1, min(requested, size))


def by_length(chunks: Sequence[Chunk], batch_size: int) -> Iterator[list[Chunk]]:
    """The chunks in batches of at most ``batch_size``, shortest first (ties in time order)."""
    size = max(1, batch_size)
    ordered = sorted(chunks, key=lambda c: (c.end_ms - c.start_ms, c.start_ms))
    for i in range(0, len(ordered), size):
        yield ordered[i : i + size]
