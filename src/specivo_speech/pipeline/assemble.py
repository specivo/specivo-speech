"""``assemble``: the stages' outputs as one timeline of final segments.

From the pipeline state (segments in time order, as recognition, alignment and
punctuation left them; the chunks; the diarization's turns):

1. **Clamp.** Every segment and its words are clamped to the chunk the segment came
   from, and the words of a segment are made monotonic, so nothing crosses a seam.
2. **Speakers.** With turns, each word gets the speaker its time overlaps most (a word
   that overlaps no turn takes its neighbour's); a segment without words gets the
   speaker of the segment's time. A segment whose words change speaker is split there.
3. **Sentences.** When the text is punctuated, a segment is split after each word that
   ends a sentence, and a segment that does not end a sentence is joined with the next
   one of the same speaker and language (at most ``MERGE_GAP_MS`` apart): a sentence that
   crosses a chunk boundary becomes one segment again.
4. **Length.** A segment longer than ``MAX_SEGMENT_MS`` is split between words.

Texts are split where the words are found in the text, so spacing and punctuation stay
as the recogniser wrote them. Two parts of a sentence are joined with a space, except in
languages written without spaces between sentences (``NO_SPACE_LANGUAGES``: Chinese,
Cantonese, Japanese). Thai, Lao, Khmer and Burmese put a space between phrases, so they
are joined with one. ``text_raw`` follows a split only when it has as many
words as ``text``; otherwise the parts have none (it is never derived from ``text``).
"""

from __future__ import annotations

import bisect
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import replace

from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages.types import Chunk, RecSegment, Turn, Word

# A segment is never longer than this (split between words).
MAX_SEGMENT_MS = 30_000
# Segments further apart than this are never joined into one sentence.
MERGE_GAP_MS = 3_000

# Languages whose text has no spaces between words or sentences.
NO_SPACE_LANGUAGES = frozenset({"zh", "yue", "ja"})

_SENTENCE_END = re.compile(r"[.!?…。！？]+[»\"”’)\]]*$")


def assemble(state: PipelineState, *, punctuated: bool) -> tuple[RecSegment, ...]:
    """The final segments of the job, in time order (see the module docstring).
    ``punctuated``: the text carries sentence punctuation (the recogniser or a
    punctuator gave it)."""
    chunks = {c.index: c for c in state.chunks}
    segments = [_clamped(s, chunks.get(s.chunk_index)) for s in state.segments or ()]
    if state.turns:
        index = _TurnIndex(state.turns)
        segments = [part for s in segments for part in _by_speaker(s, index)]
    if punctuated:
        segments = _joined_sentences([part for s in segments for part in _sentences(s)])
    return tuple(part for s in segments for part in _capped(s))


# -- 1. clamp ------------------------------------------------------------------


def _clamped(segment: RecSegment, chunk: Chunk | None) -> RecSegment:
    lo, hi = (chunk.start_ms, chunk.end_ms) if chunk is not None else (0, max(segment.end_ms, segment.start_ms))
    start = min(max(segment.start_ms, lo), hi)
    end = min(max(segment.end_ms, start), hi)
    words = segment.words
    if words is not None:
        fixed: list[Word] = []
        floor = start
        for w in words:
            w_start = min(max(w.start_ms, floor), hi)
            w_end = min(max(w.end_ms, w_start), hi)
            fixed.append(replace(w, start_ms=w_start, end_ms=w_end))
            floor = w_start
        words = tuple(fixed)
    return replace(segment, start_ms=start, end_ms=end, words=words)


# -- 2. speakers ---------------------------------------------------------------


class _TurnIndex:
    """The speaker that overlaps a time range most, in O(log n) plus the overlaps."""

    def __init__(self, turns: Sequence[Turn]) -> None:
        self._turns = sorted(turns, key=lambda t: (t.start_ms, t.end_ms))
        self._starts = [t.start_ms for t in self._turns]
        self._reach: list[int] = []  # the latest end of any turn up to each position
        latest = 0
        for t in self._turns:
            latest = max(latest, t.end_ms)
            self._reach.append(latest)

    def speaker(self, start_ms: int, end_ms: int) -> str | None:
        if end_ms <= start_ms:
            end_ms = start_ms + 1  # a word of no length still has a place in time
        overlap: Counter[str] = Counter()
        j = bisect.bisect_left(self._starts, end_ms) - 1
        while j >= 0 and self._reach[j] > start_ms:
            turn = self._turns[j]
            shared = min(turn.end_ms, end_ms) - max(turn.start_ms, start_ms)
            if shared > 0:
                overlap[turn.speaker] += shared
            j -= 1
        if not overlap:
            return None
        return min(overlap.items(), key=lambda item: (-item[1], item[0]))[0]  # ties: the lower label


def _by_speaker(segment: RecSegment, index: _TurnIndex) -> list[RecSegment]:
    if not segment.words:
        return [replace(segment, speaker=index.speaker(segment.start_ms, segment.end_ms) or segment.speaker)]
    speakers = _filled([index.speaker(w.start_ms, w.end_ms) for w in segment.words])
    if speakers[0] is None:  # no word overlaps any turn
        return [replace(segment, speaker=index.speaker(segment.start_ms, segment.end_ms) or segment.speaker)]
    cuts = [i for i in range(1, len(speakers)) if speakers[i] != speakers[i - 1]]
    parts = _split(segment, cuts)
    starts = [0, *cuts]
    return [replace(part, speaker=speakers[first]) for part, first in zip(parts, starts, strict=True)]


def _filled(speakers: list[str | None]) -> list[str | None]:
    """Words that overlap no turn take the previous word's speaker (or the next one's)."""
    out = list(speakers)
    last: str | None = None
    for i, s in enumerate(out):
        out[i] = last = s if s is not None else last
    following: str | None = None
    for i in range(len(out) - 1, -1, -1):
        out[i] = following = out[i] if out[i] is not None else following
    return out


# -- 3. sentences --------------------------------------------------------------


def _ends_sentence(text: str) -> bool:
    return bool(_SENTENCE_END.search(text.rstrip()))


def _sentences(segment: RecSegment) -> list[RecSegment]:
    words = segment.words or ()
    cuts = [i + 1 for i, w in enumerate(words[:-1]) if _ends_sentence(w.w)]
    return _split(segment, cuts) if cuts else [segment]


def _joined_sentences(segments: list[RecSegment]) -> list[RecSegment]:
    out: list[RecSegment] = []
    for segment in segments:
        if out and _joinable(out[-1], segment):
            out[-1] = _join(out[-1], segment)
        else:
            out.append(segment)
    return out


def _joinable(a: RecSegment, b: RecSegment) -> bool:
    return (
        not _ends_sentence(a.text)
        and bool(a.text)
        and a.speaker == b.speaker
        and a.language == b.language
        and (a.words is None) == (b.words is None)
        and b.start_ms - a.end_ms <= MERGE_GAP_MS
        and b.end_ms - a.start_ms <= MAX_SEGMENT_MS
    )


def _separator(language: str | None) -> str:
    """What goes between two joined texts of ``language``."""
    return "" if language is not None and language.split("-")[0].lower() in NO_SPACE_LANGUAGES else " "


def _join(a: RecSegment, b: RecSegment) -> RecSegment:
    gap = _separator(a.language)
    raw = f"{a.text_raw}{gap}{b.text_raw}".strip() if a.text_raw is not None and b.text_raw is not None else None
    words = (*a.words, *b.words) if a.words is not None and b.words is not None else None
    return replace(
        a,
        end_ms=max(a.end_ms, b.end_ms),
        text=f"{a.text}{gap}{b.text}".strip(),
        text_raw=raw,
        words=words,
        confidence=None,
    )


# -- 4. length -----------------------------------------------------------------


def _capped(segment: RecSegment) -> Iterator[RecSegment]:
    words = segment.words
    if not words or segment.end_ms - segment.start_ms <= MAX_SEGMENT_MS:
        yield segment
        return
    cuts, first = [], 0
    for i in range(1, len(words)):
        if words[i].end_ms - words[first].start_ms > MAX_SEGMENT_MS:
            cuts.append(i)
            first = i
    yield from _split(segment, cuts)


# -- splitting a segment between words ------------------------------------------


def _split(segment: RecSegment, cuts: Sequence[int]) -> list[RecSegment]:
    """``segment`` split before each word index in ``cuts`` (ascending, inside)."""
    words = segment.words or ()
    if not cuts or not words:
        return [segment]
    bounds = [0, *cuts, len(words)]
    texts = _text_parts(segment.text, words, bounds)
    raws = _raw_parts(segment.text_raw, len(words), bounds)
    parts = []
    for k in range(len(bounds) - 1):
        own = words[bounds[k] : bounds[k + 1]]
        start = segment.start_ms if k == 0 else own[0].start_ms
        end = segment.end_ms if k == len(bounds) - 2 else max(own[-1].end_ms, start)
        parts.append(
            replace(segment, start_ms=start, end_ms=end, text=texts[k], text_raw=raws[k], words=own, confidence=None)
        )
    return parts


def _text_parts(text: str, words: Sequence[Word], bounds: Sequence[int]) -> list[str]:
    """``text`` cut where the words at ``bounds`` begin; the words joined by spaces when
    they cannot all be found in it in order."""
    positions, cursor = [], 0
    for w in words:
        token = w.w.strip()
        at = text.find(token, cursor) if token else cursor
        if at < 0:
            return [" ".join(x.w.strip() for x in words[a:b]).strip() for a, b in _pairs(bounds)]
        positions.append(at)
        cursor = at + len(token)
    edges = [0, *(positions[b] for b in bounds[1:-1]), len(text)]
    return [text[a:b].strip() for a, b in _pairs(edges)]


def _raw_parts(raw: str | None, count: int, bounds: Sequence[int]) -> list[str | None]:
    tokens = raw.split() if raw is not None else []
    if raw is None or len(tokens) != count:
        return [None] * (len(bounds) - 1)
    return [" ".join(tokens[a:b]) for a, b in _pairs(bounds)]


def _pairs(bounds: Sequence[int]) -> list[tuple[int, int]]:
    return list(zip(bounds[:-1], bounds[1:], strict=True))
