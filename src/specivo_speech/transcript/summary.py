"""What a transcript says about its segments as a whole: languages, speakers, sample ranges,
overlaps and counts. Computed from the final segments, by ``build`` (a new transcript)
and by ``retime`` (one made from another)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from specivo_speech.transcript import v1

# How many sample ranges a speaker gets, and how long each is at most.
SAMPLE_RANGES = 3
SAMPLE_MAX_MS = 10_000
# Segments that are no sample of their speaker.
_UNFIT = frozenset({"overlap", v1.EDITED, v1.EDITED_RANGE_OVERLAP})


def flag_overlaps(segments: Sequence[v1.Segment]) -> None:
    """Flag (``overlap``) the segments that overlap one of another speaker."""
    found = _overlapping(segments)
    for segment in segments:
        if segment.id in found:
            segment.flags.append("overlap")


def _overlapping(segments: Sequence[v1.Segment]) -> set[int]:
    """Ids of segments that overlap a segment of another speaker (both diarized)."""
    found: set[int] = set()
    active: list[v1.Segment] = []
    for segment in segments:
        active = [a for a in active if a.end_ms > segment.start_ms]
        for other in active:
            if segment.speaker and other.speaker and other.speaker != segment.speaker:
                found.update((segment.id, other.id))
        active.append(segment)
    return found


def languages(segments: Sequence[v1.Segment]) -> list[v1.LanguageShare]:
    speech: Counter[str] = Counter()
    for s in segments:
        if s.language:
            speech[s.language] += s.end_ms - s.start_ms
    total = sum(speech.values())
    return [
        v1.LanguageShare(code=code, speech_ms=ms, share=round(ms / total, 4) if total else 0.0)
        for code, ms in sorted(speech.items(), key=lambda item: (-item[1], item[0]))
    ]


def speakers(segments: Sequence[v1.Segment]) -> list[v1.Speaker]:
    ids = list(dict.fromkeys(s.speaker for s in segments if s.speaker))
    speakers = []
    for number, sid in enumerate(ids, start=1):
        own = [s for s in segments if s.speaker == sid]
        speakers.append(
            v1.Speaker(
                id=sid,
                label=f"Speaker {number}",
                speech_ms=sum(s.end_ms - s.start_ms for s in own),
                segment_count=len(own),
                sample_ranges=_samples(own),
            )
        )
    return speakers


def _samples(own: Sequence[v1.Segment]) -> list[v1.Range]:
    """The speaker's longest segments where no one else talks and no edit silenced or
    beeped a part, at most 10 s each."""
    alone = [s for s in own if _UNFIT.isdisjoint(s.flags)]
    longest = sorted(alone, key=lambda s: (-(s.end_ms - s.start_ms), s.start_ms))[:SAMPLE_RANGES]
    return [v1.Range(start_ms=s.start_ms, end_ms=min(s.end_ms, s.start_ms + SAMPLE_MAX_MS)) for s in longest]


def stats(segments: Sequence[v1.Segment]) -> v1.Stats:
    return v1.Stats(
        segment_count=len(segments),
        word_count=sum(len(s.text.split()) for s in segments),
        speech_ms=sum(s.end_ms - s.start_ms for s in segments),
    )
