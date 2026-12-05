"""Time maps: where a moment of a source is in an output made from it.

Every job that writes media returns one, also when nothing moved, so a client has one
code path. Format ``speech-time-map`` version 1 (JSON Schema:
``schemas/speech-time-map-1.json``, generated from ``TimeMap`` by
``core.timemap_schema``):

    {"format": "speech-time-map", "version": 1, "job_id": ..., "source_file_id": ...,
     "output_file_id": ..., "source_duration_ms": ..., "output_duration_ms": ...,
     "identity": true|false,
     "spans": [{"kind": "keep"|"cut"|"silence"|"beep", "src_start_ms", "src_end_ms",
                "out_start_ms", "out_end_ms"}, ...]}

Rules:

- Spans follow the source in order, without gaps, from 0 to the source's end.
- A time ``t`` in a ``keep``, ``silence`` or ``beep`` span maps to
  ``out_start_ms + (t - src_start_ms)``; in a ``cut`` span to ``out_start_ms`` (every
  moment of a cut collapses to the cut point). The end of the source maps to the end
  of the last span. ``map_time`` and ``map_range`` do exactly this.
- ``identity`` is true when no time moved (only ``keep``, ``silence`` and ``beep``).

A conversion keeps everything (``identity``) or, with a clip, cuts what lies before
and after it. When the source's duration is not known, the last span ends where the
output ends and ``source_duration_ms`` is null. An edit's spans are its applied ranges
(``core.edits``) and the audio kept between them.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

FORMAT = "speech-time-map"
VERSION = 1


class SpanKind(StrEnum):
    KEEP = "keep"
    CUT = "cut"
    SILENCE = "silence"
    BEEP = "beep"


# The kinds whose source time is in the output, moment for moment.
_LINEAR = frozenset({SpanKind.KEEP, SpanKind.SILENCE, SpanKind.BEEP})

_KIND_TEXT = (
    "`keep`: the source's audio, unchanged (an edit may fade its edges next to an edited span). "
    "`silence`: digital silence, same length. `beep`: a tone, same length. `cut`: not in the output; "
    "`out_start_ms` = `out_end_ms`. Treat a kind you do not know like `keep` when its output length "
    "equals its source length, else like `cut`."
)


class Span(BaseModel):
    """One stretch of the source and where it is in the output."""

    model_config = ConfigDict(extra="allow")

    kind: str = Field(description=_KIND_TEXT, json_schema_extra={"x-known-values": [k.value for k in SpanKind]})
    src_start_ms: int = Field(ge=0, description="Start in the source, milliseconds (inclusive).")
    src_end_ms: int = Field(ge=0, description="End in the source, milliseconds (exclusive).")
    out_start_ms: int = Field(ge=0, description="Where the span starts in the output.")
    out_end_ms: int = Field(ge=0, description="Where it ends in the output; equal to `out_start_ms` for `cut`.")


class TimeMap(BaseModel):
    """The time map of one job that wrote media: the source's timeline onto the output's."""

    model_config = ConfigDict(extra="allow")

    format: Literal["speech-time-map"] = FORMAT
    version: Literal[1] = VERSION
    job_id: uuid.UUID = Field(description="The job that wrote the output (a conversion or an edit).")
    source_file_id: uuid.UUID | None = Field(description="The file the job read.")
    output_file_id: uuid.UUID | None = Field(
        default=None,
        description="The output this map is for, when the job wrote one output. Null for a conversion with "
        "`channels: split` (every output shares the map).",
    )
    source_duration_ms: int | None = Field(
        ge=0, description="The source's length; null when it was not measured (a clip of a video)."
    )
    output_duration_ms: int = Field(
        ge=0,
        description="The output's length as decoded. Encoders may add a few milliseconds at the end, so it can "
        "differ slightly from the last span's `out_end_ms`.",
    )
    identity: bool = Field(description="True when no time moved: every source time maps to itself.")
    spans: list[Span] = Field(min_length=1, description="In source order, without gaps, from 0.")
    job_ids: list[uuid.UUID] | None = Field(
        default=None,
        description="Only in a composed map (`GET /v1/edits/{id}/time-map?relative_to=`): the jobs whose maps "
        "it is made of, from `source_file_id` onwards; the last is `job_id`. Added in 0.3.0.",
    )


def _span(kind: str, src: tuple[int, int], out: tuple[int, int]) -> dict[str, Any]:
    return {
        "kind": str(kind),
        "src_start_ms": src[0],
        "src_end_ms": src[1],
        "out_start_ms": out[0],
        "out_end_ms": out[1],
    }


@dataclass(frozen=True)
class Ids:
    """Whose map it is: the job, the file it read, and the output (one output only)."""

    job_id: uuid.UUID
    source_file_id: uuid.UUID | None
    output_file_id: uuid.UUID | None = None


def _document(
    ids: Ids, durations: tuple[int | None, int], spans: list[dict[str, Any]], identity: bool | None = None
) -> dict[str, Any]:
    """The map; ``durations``: the source's (None: not measured) and the output's."""
    if identity is None:
        identity = all(s["kind"] != SpanKind.CUT for s in spans)
    return {
        "format": FORMAT,
        "version": VERSION,
        "job_id": str(ids.job_id),
        "source_file_id": str(ids.source_file_id) if ids.source_file_id else None,
        "output_file_id": str(ids.output_file_id) if ids.output_file_id else None,
        "source_duration_ms": durations[0],
        "output_duration_ms": durations[1],
        "identity": identity,
        "spans": spans,
    }


# -- conversions ------------------------------------------------------------------------


def spans_for_clip(start_ms: int, output_ms: int, source_ms: int | None) -> list[dict[str, Any]]:
    """The spans of a clip of ``output_ms`` that starts at ``start_ms`` of the source."""
    end = start_ms + output_ms
    if source_ms is not None:
        end = min(end, source_ms)
    spans = []
    if start_ms > 0:
        spans.append(_span(SpanKind.CUT, (0, start_ms), (0, 0)))
    spans.append(_span(SpanKind.KEEP, (start_ms, end), (0, end - start_ms)))
    if source_ms is not None and source_ms > end:
        spans.append(_span(SpanKind.CUT, (end, source_ms), (end - start_ms, end - start_ms)))
    return spans


def for_conversion(
    ids: Ids, *, source_duration_ms: int | None, output_duration_ms: int, clip_start_ms: int | None
) -> dict[str, Any]:
    """The map of a conversion: the identity (``clip_start_ms`` None: the whole source),
    or the clip from ``clip_start_ms`` that the output holds (``output_duration_ms``
    long, as decoded)."""
    if clip_start_ms is None:
        # The whole source: its own length on both sides (encoders differ by a few ms).
        whole = source_duration_ms if source_duration_ms is not None else output_duration_ms
        spans = [_span(SpanKind.KEEP, (0, whole), (0, whole))]
    else:
        spans = spans_for_clip(clip_start_ms, output_duration_ms, source_duration_ms)
    return _document(ids, (source_duration_ms, output_duration_ms), spans, identity=clip_start_ms is None)


# -- edits --------------------------------------------------------------------------------


def spans_for_ranges(source_ms: int, ranges: Sequence[tuple[str, int, int]]) -> list[dict[str, Any]]:
    """The spans of an edit: ``ranges`` (kind, start, end) sorted, apart or touching,
    inside ``[0, source_ms]``, of kind ``silence``, ``beep`` or ``cut``; ``keep`` spans
    fill the rest. ``ValueError`` when the ranges break that."""
    spans: list[dict[str, Any]] = []
    src = out = 0

    def add(kind: str, end: int) -> None:
        nonlocal src, out
        length = 0 if kind == SpanKind.CUT else end - src
        spans.append(_span(kind, (src, end), (out, out + length)))
        src, out = end, out + length

    for kind, start, end in ranges:
        if not src <= start < end <= source_ms or kind == SpanKind.KEEP:
            raise ValueError(f"range {kind} {start}-{end} is out of order or out of [0, {source_ms}]")
        if start > src:
            add(SpanKind.KEEP, start)
        add(kind, end)
    if src < source_ms or not spans:
        add(SpanKind.KEEP, source_ms)
    return spans


def for_edit(
    ids: Ids, *, source_duration_ms: int, output_duration_ms: int, ranges: Sequence[tuple[str, int, int]]
) -> dict[str, Any]:
    """The map of an edit of a source ``source_duration_ms`` long (as decoded) whose
    applied ranges are ``ranges``."""
    spans = spans_for_ranges(source_duration_ms, ranges)
    return _document(ids, (source_duration_ms, output_duration_ms), spans)


# -- using a map -----------------------------------------------------------------------


def _find(spans: Sequence[dict[str, Any]], t: int) -> dict[str, Any]:
    if not spans or t < spans[0]["src_start_ms"] or t > spans[-1]["src_end_ms"]:
        raise ValueError(f"{t} ms is outside the source")
    lo, hi = 0, len(spans) - 1
    while lo < hi:  # the last span whose start is at or before t
        mid = (lo + hi + 1) // 2
        if spans[mid]["src_start_ms"] <= t:
            lo = mid
        else:
            hi = mid - 1
    return spans[lo]


def map_time(spans: Sequence[dict[str, Any]], t: int) -> int:
    """Where source time ``t`` (ms, from 0 to the source's end) is in the output."""
    span = _find(spans, t)
    if span["kind"] == SpanKind.CUT or span["out_end_ms"] == span["out_start_ms"]:
        return span["out_start_ms"]
    return span["out_start_ms"] + min(t, span["src_end_ms"]) - span["src_start_ms"]


def map_range(spans: Sequence[dict[str, Any]], start: int, end: int) -> tuple[int, int] | None:
    """Where the source range ``[start, end)`` is in the output: both ends mapped; None
    when nothing of it is left (it lies wholly inside cuts)."""
    out_start, out_end = map_time(spans, start), map_time(spans, end)
    return (out_start, out_end) if out_end > out_start else None


def is_linear(kind: str) -> bool:
    """A span kind whose source time is in the output moment for moment."""
    return kind in _LINEAR


# -- composing maps ----------------------------------------------------------------------

# How much longer one step's output may be than the next step's measured source and still
# be its audio (encoders add or drop a few milliseconds at the end).
DRIFT_MS = 50


def _merged(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Neighbouring spans of one kind that continue each other, as one span."""
    merged: list[dict[str, Any]] = []
    for span in spans:
        last = merged[-1] if merged else None
        if (
            last is not None
            and last["kind"] == span["kind"]
            and last["src_end_ms"] == span["src_start_ms"]
            and last["out_end_ms"] == span["out_start_ms"]
        ):
            last["src_end_ms"], last["out_end_ms"] = span["src_end_ms"], span["out_end_ms"]
        elif span["src_end_ms"] > span["src_start_ms"]:
            merged.append(dict(span))
    return merged


def _through(span: dict[str, Any], second: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """A span of the first map carried through the second: split where the second's
    spans meet. Its output stretch ``[out_start, out_end)`` is a stretch of the second
    map's source; past the second map's end it maps to that end (encoders differ by a
    few milliseconds)."""
    src0, y0, y1 = span["src_start_ms"], span["out_start_ms"], span["out_end_ms"]
    if span["kind"] == SpanKind.CUT or y1 <= y0:
        point = map_time(second, min(y0, second[-1]["src_end_ms"]))
        return [_span(SpanKind.CUT, (src0, span["src_end_ms"]), (point, point))]
    parts: list[dict[str, Any]] = []
    for b in second:
        start, end = max(y0, b["src_start_ms"]), min(y1, b["src_end_ms"])
        if end <= start:
            continue
        src = (src0 + start - y0, src0 + end - y0)
        if b["kind"] == SpanKind.CUT or b["out_end_ms"] == b["out_start_ms"]:
            parts.append(_span(SpanKind.CUT, src, (b["out_start_ms"], b["out_start_ms"])))
            continue
        kind = span["kind"] if b["kind"] == SpanKind.KEEP else b["kind"]
        offset = b["out_start_ms"] - b["src_start_ms"]
        parts.append(_span(kind, src, (start + offset, end + offset)))
    end_of_second = second[-1]["src_end_ms"]
    if y1 > end_of_second:
        parts.append(_past_the_end(span, second[-1], max(y0, end_of_second)))
    return parts


def _past_the_end(span: dict[str, Any], last: dict[str, Any], start: int) -> dict[str, Any]:
    """The part of ``span`` whose output lies past the end of the next map's source:
    within ``DRIFT_MS`` (an encoder's few milliseconds) it continues the next map's last
    span when that one is linear; beyond, or after a cut, it is cut at the end."""
    src = (span["src_start_ms"] + start - span["out_start_ms"], span["src_end_ms"])
    end = last["out_end_ms"]
    if (
        span["out_end_ms"] - start <= DRIFT_MS
        and last["kind"] != SpanKind.CUT
        and last["out_end_ms"] > last["out_start_ms"]
    ):
        kind = span["kind"] if last["kind"] == SpanKind.KEEP else last["kind"]
        return _span(kind, src, (end, end + src[1] - src[0]))
    return _span(SpanKind.CUT, src, (end, end))


def compose(first: Sequence[dict[str, Any]], second: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The spans of ``first`` (A onto B) followed by ``second`` (B onto C): A onto C.
    A stretch is ``cut`` when either map cuts it; otherwise it keeps the second map's
    kind, or the first's where the second keeps it (silenced, then kept, stays
    ``silence``)."""
    if not first or not second:
        raise ValueError("a map has no spans")
    return _merged([part for span in first for part in _through(span, second)])


def composed(maps: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """One map from a chain of maps, oldest first, each one's source the previous one's
    output: from the first's source to the last's output, with ``job_ids``."""
    if not maps:
        raise ValueError("no maps")
    spans = list(maps[0]["spans"])
    for later in maps[1:]:
        spans = compose(spans, later["spans"])
    last = maps[-1]
    document = _document(
        Ids(uuid.UUID(last["job_id"]), _uuid(maps[0]["source_file_id"]), _uuid(last["output_file_id"])),
        (maps[0]["source_duration_ms"], last["output_duration_ms"]),
        spans,
    )
    return {**document, "job_ids": [m["job_id"] for m in maps]}


def _uuid(value: object) -> uuid.UUID | None:
    return uuid.UUID(str(value)) if value else None
