"""Time maps: where a moment of a source is in an output made from it.

Every job that writes media returns one, also when nothing moved, so a client has one
code path. Format ``speech-time-map`` version 1:

    {"format": "speech-time-map", "version": 1, "job_id": ..., "source_file_id": ...,
     "source_duration_ms": ..., "output_duration_ms": ..., "identity": true|false,
     "spans": [{"kind": "keep"|"cut"|..., "src_start_ms", "src_end_ms",
                "out_start_ms", "out_end_ms"}, ...]}

Spans follow the source in order without gaps. A time ``t`` inside a ``keep`` span maps
to ``out_start_ms + (t - src_start_ms)``; inside a ``cut`` span to ``out_start_ms``
(every moment of a cut collapses to the cut point). A conversion keeps everything
(``identity``) or, with a clip, cuts what lies before and after it. When the source's
duration is not known, the last span ends where the output ends and
``source_duration_ms`` is null.
"""

from __future__ import annotations

import uuid
from typing import Any

FORMAT = "speech-time-map"
VERSION = 1


def _span(kind: str, src: tuple[int, int], out: tuple[int, int]) -> dict[str, Any]:
    return {"kind": kind, "src_start_ms": src[0], "src_end_ms": src[1], "out_start_ms": out[0], "out_end_ms": out[1]}


def spans_for_clip(start_ms: int, output_ms: int, source_ms: int | None) -> list[dict[str, Any]]:
    """The spans of a clip of ``output_ms`` that starts at ``start_ms`` of the source."""
    end = start_ms + output_ms
    if source_ms is not None:
        end = min(end, source_ms)
    spans = []
    if start_ms > 0:
        spans.append(_span("cut", (0, start_ms), (0, 0)))
    spans.append(_span("keep", (start_ms, end), (0, end - start_ms)))
    if source_ms is not None and source_ms > end:
        spans.append(_span("cut", (end, source_ms), (end - start_ms, end - start_ms)))
    return spans


def for_conversion(
    *,
    job_id: uuid.UUID,
    source_file_id: uuid.UUID | None,
    source_duration_ms: int | None,
    output_duration_ms: int,
    clip_start_ms: int | None,
) -> dict[str, Any]:
    """The map of a conversion: the identity (``clip_start_ms`` None: the whole source),
    or the clip from ``clip_start_ms`` that the output holds (``output_duration_ms``
    long, as decoded)."""
    identity = clip_start_ms is None
    if identity:
        # The whole source: its own length on both sides (encoders differ by a few ms).
        whole = source_duration_ms if source_duration_ms is not None else output_duration_ms
        spans = [_span("keep", (0, whole), (0, whole))]
    else:
        spans = spans_for_clip(clip_start_ms or 0, output_duration_ms, source_duration_ms)
    return {
        "format": FORMAT,
        "version": VERSION,
        "job_id": str(job_id),
        "source_file_id": str(source_file_id) if source_file_id else None,
        "source_duration_ms": source_duration_ms,
        "output_duration_ms": output_duration_ms,
        "identity": identity,
        "spans": spans,
    }
