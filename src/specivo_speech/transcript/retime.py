"""A transcript carried onto an edited file's timeline (added in 0.4.0).

An edit silences, beeps or cuts ranges of a recording, usually to remove what was said
there. ``retime`` makes the transcript of the edited file from the source's: times go
through the edit's time map, and what was said in an applied range is in no field of the
new document. It is therefore built field by field from what is known to be safe, never
copied and cleaned: unknown fields, diagnostics and free text of the old document stay
behind, and everything derived from the segments is computed anew.

A segment touches an applied range when its time, or the time of one of its words, does
(a word of no length counts ``AROUND_MS`` longer on both sides: its time is a point where an
aligner or a clamp put it). Then it is:

- wholly inside: gone;
- with word times, and every word found in its text: the words that overlap a range by
  any amount are cut out of ``words`` and ``text`` (``transcript.word_cut``), the segment
  is flagged ``edited``; gone when no word is left;
- otherwise nobody can tell which words were in the range: the text is kept whole, the
  segment is flagged ``edited_range_overlap`` and named by the document's
  ``text_not_trimmed`` warning.

Either way its ``confidence`` becomes null (it is about a text that is no longer there).

Text at no known time: an aligner leaves words untimed (numbers, often) and makes the
segment as short as the words it did time. Such a text may come from anywhere in its chunk,
so it counts as touched by a range up to ``CHUNK_MS`` away. Segments around it say nothing:
they can overlap. When in doubt a segment is flagged: a needless flag costs a look, a missed
one leaks.

``text_raw`` is null on every segment, touched or not: the recogniser's plain words are
given to segments by times of their own, so a segment's can hold a neighbour's word.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from operator import itemgetter
from typing import Any

from specivo_speech.core import timemap
from specivo_speech.transcript import summary, v1
from specivo_speech.transcript.word_cut import Located, locate

# The request's keys a transcript states (options and model ids, nothing recognised).
_REQUEST = (
    "language",
    "language_candidates",
    "code_switching",
    "tier",
    "models",
    "word_timings",
    "diarization",
    "retention",
    "processing",
)
# A stage's fields that say how it ran; ``detected`` (shares over the whole recording) is
# not among them, ``models`` and ``skipped_languages`` are limited to the languages left.
_STAGE = (
    "stage",
    "status",
    "model",
    "library",
    "location",
    "vendor",
    "region",
    "device",
    "fallback_from",
    "confidence_kind",
    "word_unit",
    "candidates",
    "duration_ms",
)
# The longest chunk of a local recogniser, which is as far as a segment's untimed text can be
# from its timed words, and the audio an aligner reads around a segment, which is as far as
# a word can be from the bounds it was recognised in (the engines' own constants; a test
# compares them). A remote recogniser's chunk may be as long as the file.
CHUNK_MS = 30_000
AROUND_MS = 500
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")

# What each warning says in a re-timed transcript: our words, not the old document's. Those
# about the language mix of the whole recording are left out: the mix is another one now.
_MESSAGES = {
    "word_timings_unavailable": "No word times: no aligner is installed for the language.",
    "diarization_unavailable": "No speaker separation: no model is installed for it.",
    "alignment_unavailable": "No word times: no aligner is installed.",
    "alignment_failed": "The alignment stage failed.",
    "diarization_failed": "The diarization stage failed.",
    "punctuation_failed": "The punctuation stage failed.",
    "language_id_failed": "The language identification stage failed.",
    "language_uncertain": "The language was detected with a low share.",
}
NOT_TRIMMED_MESSAGE = (
    "An edited range touches these segments, or may: their words have no usable times. Their text is kept whole "
    "and may hold what the range removed."
)


class RetimeError(ValueError):
    """The transcript cannot be re-timed. The message is ours and quotes no content."""


@dataclass(frozen=True)
class Edit:
    """The edit and the new transcript's own fields. ``time_map``: the edit's."""

    transcript_id: uuid.UUID
    job_id: uuid.UUID
    created_at: datetime
    source_file_id: uuid.UUID
    output_file_id: uuid.UUID
    time_map: Mapping[str, Any]
    client_ref: str | None = None
    metadata: dict[str, Any] | None = None
    # The files on the old transcript's timeline (``store.repos.jobs.timeline_files``): an edit
    # with several outputs wrote them all, and the transcript names the first.
    same_timeline: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class Retimed:
    document: dict[str, Any]
    not_trimmed: list[int]  # segments of the new document whose text is kept whole


def read(raw: bytes) -> v1.Transcript:
    """The document of this JSON (about 25 times its size in memory, the new one included;
    by way of plain values, which share their strings, it is less than straight from JSON).
    ``RetimeError`` when it is no transcript."""
    try:
        return v1.Transcript.model_validate(json.loads(raw))
    except ValueError:  # its text quotes the document
        raise RetimeError("the transcript is not a valid document") from None


def retime(old: v1.Transcript, edit: Edit) -> Retimed:
    """The transcript of the edit's output made from ``old``, the transcript on the timeline
    of the edit's input (else ``RetimeError``)."""
    named = old.source.timeline.file_id
    shared = named in edit.same_timeline and edit.source_file_id in edit.same_timeline
    if named != edit.source_file_id and not shared:
        raise RetimeError("the transcript is not on the edited file's timeline")
    segments, speakers = _segments(old.segments, _Timeline.of(edit.time_map), _reach(old.stages))
    new = _document(old, edit, segments, speakers)
    not_trimmed = [s.id for s in segments if v1.EDITED_RANGE_OVERLAP in s.flags]
    return Retimed(new.model_dump(mode="json", exclude_unset=True), not_trimmed)


# -- the timeline -----------------------------------------------------------------------


@dataclass(frozen=True)
class _Timeline:
    """The edit's spans, and its applied ranges with neighbours of any action joined."""

    spans: Sequence[dict[str, Any]]
    ranges: list[tuple[int, float]]

    @classmethod
    def of(cls, time_map: Mapping[str, Any]) -> _Timeline:
        spans = time_map["spans"]
        end = spans[-1]["src_end_ms"]
        ranges: list[tuple[int, float]] = []
        for span in spans:
            if span["kind"] == timemap.SpanKind.KEEP:
                continue
            # What a transcript places after the last sample was said before it.
            start, stop = span["src_start_ms"], math.inf if span["src_end_ms"] >= end else span["src_end_ms"]
            if ranges and ranges[-1][1] >= start:
                start = ranges.pop()[0]
            ranges.append((start, stop))
        return cls(spans, ranges)

    @property
    def end_ms(self) -> int:
        return self.spans[-1]["src_end_ms"]

    def touches(self, start: float, end: float) -> bool:
        """An applied range shares time with ``[start, end)``; for a moment (no length)
        its edges count too."""
        moment = start == end
        # The last range that starts before the end: ranges are apart, so it ends last too.
        last = bisect_right(self.ranges, end - (not moment), key=itemgetter(0)) - 1
        return last >= 0 and (self.ranges[last][1] >= start if moment else self.ranges[last][1] > start)

    def touches_word(self, word: v1.Word) -> bool:
        if word.start_ms == word.end_ms:
            return self.touches(word.start_ms - AROUND_MS, word.end_ms + AROUND_MS)
        return self.touches(word.start_ms, word.end_ms)

    def covers(self, start: int, end: int) -> bool:
        last = bisect_right(self.ranges, start, key=itemgetter(0)) - 1
        return last >= 0 and end <= self.ranges[last][1]

    def moved(self, start: int, end: int) -> tuple[int, int]:
        """The stretch on the output's timeline, at least 1 ms long."""
        out = timemap.map_range(self.spans, min(start, self.end_ms), min(end, self.end_ms))
        if out is None:
            at = timemap.map_time(self.spans, min(start, self.end_ms))
            return at, at + 1
        return out


# -- segments -----------------------------------------------------------------------------


def _reach(stages: Sequence[v1.Stage]) -> float:
    """How far from a segment's timed words its untimed text may have been said."""
    remote = any(stage.stage == "recognition" and stage.location == "remote" for stage in stages)
    return math.inf if remote else CHUNK_MS + AROUND_MS


def _segments(old: Sequence[v1.Segment], timeline: _Timeline, reach: float) -> tuple[list[v1.Segment], dict[str, str]]:
    """The segments left, and the new id of each speaker left (by first speech)."""
    speakers: dict[str, str] = {}
    segments: list[v1.Segment] = []
    for segment in old:
        new = _segment(segment, reach, timeline)
        if new is None:
            continue
        new.id = len(segments)
        if segment.speaker:
            new.speaker = speakers.setdefault(segment.speaker, f"S{len(speakers) + 1}")
        segments.append(new)
    summary.flag_overlaps(segments)
    return segments, speakers


@dataclass
class _Content:
    """What a new segment says: everything of it that can hold words."""

    text: str
    words: list[v1.Word] | None
    word_timings: v1.WordTimings
    confidence: float | None = None
    flags: list[str] = field(default_factory=list)


def _segment(old: v1.Segment, reach: float, timeline: _Timeline) -> v1.Segment | None:
    """The segment on the new timeline; None when nothing of it is left."""
    if timeline.covers(old.start_ms, old.end_ms):
        return None
    content = _content(old, reach, timeline)
    if content is None:
        return None
    start, end = timeline.moved(old.start_ms, old.end_ms)
    return v1.Segment(
        id=0,  # its position, once the list is known
        start_ms=start,
        end_ms=end,
        speaker=None,
        language=old.language,
        text=content.text,
        text_raw=None,
        confidence=content.confidence,
        words=None if content.words is None else _moved_words(content.words, timeline, (start, end)),
        word_timings=content.word_timings,
        flags=content.flags,
    )


def _moved_words(words: Sequence[v1.Word], timeline: _Timeline, bounds: tuple[int, int]) -> list[v1.Word]:
    moved = []
    floor, end = bounds
    for word in words:
        out = [timemap.map_time(timeline.spans, min(t, timeline.end_ms)) for t in (word.start_ms, word.end_ms)]
        floor = min(max(out[0], floor), end)
        moved.append(v1.Word(w=word.w, start_ms=floor, end_ms=min(max(out[1], floor), end), conf=word.conf))
    return moved


def _content(old: v1.Segment, reach: float, timeline: _Timeline) -> _Content | None:
    located = locate(old.text, [w.w for w in old.words]) if old.words else None
    if not _touched(old, located, reach, timeline):
        flags = [f for f in old.flags if f in v1.SEGMENT_FLAGS and f != "overlap"]  # overlap: computed anew
        return _Content(old.text, old.words, old.word_timings, old.confidence, flags)
    if old.words is None or located is None:
        timings = old.word_timings if old.words is None else "failed"
        return _Content(old.text, None, timings, flags=_edited_flags(old, v1.EDITED_RANGE_OVERLAP))
    return _trimmed(old, old.words, located, timeline)


def _touched(old: v1.Segment, located: Located | None, reach: float, timeline: _Timeline) -> bool:
    """A range may have removed something this segment says."""
    if old.words is None:  # as long as it was recognised
        return timeline.touches(old.start_ms - AROUND_MS, old.end_ms + AROUND_MS)
    if located is None:  # as long as its timed words
        return timeline.touches(old.start_ms - reach, old.end_ms + reach)
    return timeline.touches(old.start_ms, old.end_ms) or any(map(timeline.touches_word, old.words))


def _edited_flags(old: v1.Segment, flag: str) -> list[str]:
    earlier = [f for f in old.flags if f in ("forced_cut", v1.EDITED, v1.EDITED_RANGE_OVERLAP) and f != flag]
    return [*earlier, flag]


def _trimmed(old: v1.Segment, words: Sequence[v1.Word], located: Located, timeline: _Timeline) -> _Content | None:
    """Without the words in an applied range; None when that leaves nothing said."""
    removed = {i for i, w in enumerate(words) if timeline.touches_word(w)}
    text, kept = located.without(removed)
    if not kept:
        return None
    return _Content(text, [words[i] for i in kept], old.word_timings, flags=_edited_flags(old, v1.EDITED))


# -- the document ----------------------------------------------------------------------------


def _document(old: v1.Transcript, edit: Edit, segments: list[v1.Segment], speakers: Mapping[str, str]) -> v1.Transcript:
    languages = summary.languages(segments)
    codes = {share.code for share in languages}
    channels = {} if old.source.channels is None else {"channels": old.source.channels}
    return v1.Transcript(
        format=v1.FORMAT,
        version=v1.VERSION,
        id=edit.transcript_id,
        job_id=edit.job_id,
        created_at=edit.created_at,
        complete=old.complete,
        client_ref=edit.client_ref,
        metadata=edit.metadata,
        source=v1.Source(
            file_id=old.source.file_id,
            duration_ms=edit.time_map["output_duration_ms"],
            **channels,
            timeline=v1.Timeline(file_id=edit.output_file_id, edit_id=edit.job_id, derived_from=old.id),
        ),
        request={key: old.request[key] for key in _REQUEST if key in old.request},
        languages=languages,
        stages=[_stage(stage, codes) for stage in old.stages if stage.stage in v1.STAGES],
        speakers=_speakers(old.speakers, segments, speakers),
        segments=segments,
        warnings=_warnings(old.warnings, segments, codes),
        stats=summary.stats(segments),
    )


def _speakers(
    old: Sequence[v1.Speaker], segments: Sequence[v1.Segment], new_ids: Mapping[str, str]
) -> list[v1.Speaker]:
    """Computed anew; only a speaker's channel comes from the old document."""
    channels = {new_ids[s.id]: s.channel for s in old if s.id in new_ids and s.channel is not None}
    speakers = summary.speakers(segments)
    for speaker in speakers:
        if speaker.id in channels:
            speaker.channel = channels[speaker.id]
    return speakers


def _stage(old: v1.Stage, codes: set[str]) -> v1.Stage:
    """How the stage ran, without what it found (a language the edit removed included)."""
    given = old.model_dump(exclude_unset=True, include=set(_STAGE))
    if old.reason is not None and _CODE.fullmatch(old.reason):
        given["reason"] = old.reason
    if models := {code: model for code, model in (old.models or {}).items() if code in codes}:
        given["models"] = models
    if skipped := [code for code in old.skipped_languages or () if code in codes]:
        given["skipped_languages"] = skipped
    return v1.Stage(**given)


def _warnings(
    old: Sequence[v1.TranscriptWarning], segments: Sequence[v1.Segment], codes: set[str]
) -> list[v1.TranscriptWarning]:
    found = [_warning(w, segments) for w in old if w.code in _MESSAGES and (w.language is None or w.language in codes)]
    if not_trimmed := [s.id for s in segments if v1.EDITED_RANGE_OVERLAP in s.flags]:
        found.append(
            v1.TranscriptWarning(
                code=v1.TEXT_NOT_TRIMMED,
                message=NOT_TRIMMED_MESSAGE,
                segments=len(not_trimmed),
                segment_ids=not_trimmed,
            )
        )
    return found


def _warning(old: v1.TranscriptWarning, segments: Sequence[v1.Segment]) -> v1.TranscriptWarning:
    given: dict[str, Any] = {"code": old.code, "message": _MESSAGES[old.code]}
    if old.stage in v1.STAGES:
        given["stage"] = old.stage
    if old.language is not None:
        given["language"] = old.language
    if old.stage == "alignment":
        given["segments"] = sum(
            s.word_timings in ("unavailable", "failed") and old.language in (None, s.language) for s in segments
        )
    return v1.TranscriptWarning(**given)
