"""Segments as subtitle cues: one cue per segment, split further when it is too long.

A segment longer than ``max_cue_ms`` or with more than ``max_line_chars`` characters
of text is split:

- **With word timings** (every word found in the text, in order, none longer than
  ``max_line_chars``): between words, as many words per cue as fit both limits. A cue
  starts at its first word (the first cue at the segment's start) and ends where the
  next cue starts, or ``TAIL_MS`` after its last word when a pause follows (the last
  cue at the segment's end).
- **Otherwise** in proportion to the text: pieces of at most ``max_line_chars`` and
  short enough that their share of the segment's time fits ``max_cue_ms``, cut at the
  last space that fits. Text without spaces (Chinese, Japanese, a long word) is cut
  between grapheme clusters, never inside one. A piece is never shorter than
  ``MIN_PIECE_CHARS`` for the time limit alone, so a short text over a long silence
  stays one cue. Times are shared in proportion to the characters.

Every cue has ``end_ms > start_ms`` and text: when the time is too short for the pieces
(less than a millisecond each), the segment stays one cue.

The text of a segment's cues joined (with a space where it was cut at one) is the
segment's text.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from specivo_speech.transcript import v1

MIN_PIECE_CHARS = 8
# With word timings, a cue followed by a pause ends this long after its last word.
TAIL_MS = 500

_ZWJ = "‍"


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str
    speaker: str | None  # the speaker's id in the transcript


@dataclass(frozen=True)
class Limits:
    max_cue_ms: int = 7000
    max_line_chars: int = 84


def cues(segments: Sequence[v1.Segment], limits: Limits) -> list[Cue]:
    return [cue for segment in segments for cue in segment_cues(segment, limits)]


def segment_cues(segment: v1.Segment, limits: Limits) -> list[Cue]:
    text = segment.text
    if not text:
        return []
    duration = segment.end_ms - segment.start_ms
    if duration <= limits.max_cue_ms and len(text) <= limits.max_line_chars:
        return [Cue(segment.start_ms, segment.end_ms, text, segment.speaker)]
    pieces = _by_words(segment, limits) or _by_length(segment, limits)
    return [Cue(start, end, piece, segment.speaker) for start, end, piece in pieces]


# -- by word timings ------------------------------------------------------------------


def _by_words(segment: v1.Segment, limits: Limits) -> list[tuple[int, int, str]] | None:
    words = segment.words
    if not words:
        return None
    positions = _word_positions(segment.text, [w.w for w in words])
    if positions is None or any(len(w.w) > limits.max_line_chars for w in words):
        return None
    firsts = list(_groups(segment, positions, limits))
    starts = [segment.start_ms, *(words[i].start_ms for i in firsts[1:])]
    if not _increasing([*starts, segment.end_ms]):
        return None  # words of no length at the cuts: share the time by length instead
    lasts = [i - 1 for i in firsts[1:]]
    # A cue ends where the next begins, or soon after its last word when a pause follows.
    pairs = zip(starts[:-1], starts[1:], lasts, strict=True)
    ends = [max(min(nxt, words[last].end_ms + TAIL_MS), start + 1) for start, nxt, last in pairs]
    texts = _slices(segment.text, [positions[i] for i in firsts[1:]])
    return list(zip(starts, [*ends, segment.end_ms], texts, strict=True))


def _increasing(times: Sequence[int]) -> bool:
    return all(b > a for a, b in zip(times, times[1:], strict=False))


def _word_positions(text: str, words: Sequence[str]) -> list[int] | None:
    """Where each word begins in ``text``; None when one is not found in order."""
    positions, cursor = [], 0
    for word in words:
        at = text.find(word, cursor) if word else cursor
        if at < 0:
            return None
        positions.append(at)
        cursor = at + len(word)
    return positions


def _groups(segment: v1.Segment, positions: Sequence[int], limits: Limits) -> Iterator[int]:
    """The index of the first word of each cue."""
    words = segment.words or []
    first = 0
    yield first
    for i in range(1, len(words)):
        start_ms = segment.start_ms if first == 0 else words[first].start_ms
        chars = positions[i] + len(words[i].w) - positions[first]
        following = words[i + 1].start_ms if i + 1 < len(words) else segment.end_ms
        end_ms = min(words[i].end_ms + TAIL_MS, following)  # where the cue would end
        if end_ms - start_ms > limits.max_cue_ms or chars > limits.max_line_chars:
            first = i
            yield first


def _slices(text: str, cuts: Sequence[int]) -> list[str]:
    edges = [0, *cuts, len(text)]
    return [text[a:b].strip() for a, b in zip(edges, edges[1:], strict=False)]


# -- in proportion to the text ------------------------------------------------------


def _by_length(segment: v1.Segment, limits: Limits) -> list[tuple[int, int, str]]:
    text = segment.text
    duration = segment.end_ms - segment.start_ms
    by_time = (limits.max_cue_ms - 1) * len(text) // max(duration, 1)
    limit = min(limits.max_line_chars, max(MIN_PIECE_CHARS, by_time))
    edges = _cut_points(text, limit, limits.max_line_chars)
    starts = [segment.start_ms + duration * e // len(text) for e in edges[:-1]]
    if not _increasing([*starts, segment.end_ms]):  # too little time for the pieces: keep it whole
        return [(segment.start_ms, segment.end_ms, text)]
    ends = [*starts[1:], segment.end_ms]
    return list(zip(starts, ends, _slices(text, edges[1:-1]), strict=True))


def _cut_points(text: str, limit: int, max_chars: int) -> list[int]:
    """0, the start of each later piece, and ``len(text)``."""
    edges, begin = [0], 0
    while len(text) - begin > limit:
        cut = _cut(text, begin, limit, max_chars)
        begin = cut
        while begin < len(text) and text[begin].isspace():
            begin += 1
        edges.append(begin)
    edges.append(len(text))
    return edges


def _cut(text: str, begin: int, limit: int, max_chars: int) -> int:
    """The end of the piece that starts at ``begin``: the last space within ``limit``;
    else the next space (or the end), so a word stays whole, when the text has spaces
    and the piece stays within ``max_chars``; else a grapheme boundary within ``limit``."""
    space = text.rfind(" ", begin + 1, begin + limit + 1)
    if space > begin:
        return space
    if " " in text:
        after = text.find(" ", begin + limit)
        end = len(text) if after < 0 else after
        if end - begin <= max_chars:
            return end
    return grapheme_boundary(text, begin + limit, begin)


def grapheme_boundary(text: str, at: int, floor: int) -> int:
    """``at``, moved back (not below ``floor + 1``, then forward) until no grapheme
    cluster is cut: not before a combining mark, a variation selector, an emoji modifier,
    a tag character or a joiner, not after a joiner, not inside a pair of regional
    indicators. (Text is NFC, so Hangul comes composed.)"""
    cut = at
    while cut > floor + 1 and not _boundary(text, cut):
        cut -= 1
    while cut < len(text) and not _boundary(text, cut):
        cut += 1
    return cut


def _boundary(text: str, i: int) -> bool:
    if i <= 0 or i >= len(text):
        return True
    before, after = text[i - 1], text[i]
    if after == _ZWJ or before == _ZWJ or _extends(after):
        return False
    if _regional(before) and _regional(after):
        return _regional_run(text, i) % 2 == 0
    return True


def _extends(ch: str) -> bool:
    """A character that belongs to the cluster before it: a combining mark, an emoji
    skin-tone modifier, a tag character (subdivision flags)."""
    return (
        unicodedata.category(ch) in ("Mn", "Mc", "Me")
        or "\U0001f3fb" <= ch <= "\U0001f3ff"
        or "\U000e0020" <= ch <= "\U000e007f"
    )


def _regional(ch: str) -> bool:
    return "\U0001f1e6" <= ch <= "\U0001f1ff"


def _regional_run(text: str, i: int) -> int:
    """How many regional indicators come right before ``i``."""
    n = 0
    while i - n - 1 >= 0 and _regional(text[i - n - 1]):
        n += 1
    return n
