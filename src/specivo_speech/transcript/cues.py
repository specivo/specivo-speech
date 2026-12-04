"""Segments as subtitle cues: one cue per segment, split further when it is too long.

A segment longer than ``max_cue_ms`` or with more than ``max_line_chars`` characters
of text is split:

- **With word timings** (every word found in the text, in order, none longer than
  ``max_line_chars``): between words, as many words per cue as fit both limits. A cue
  starts at its first word (the first cue at the segment's start) and ends where the
  next cue starts (the last at the segment's end).
- **Otherwise** in proportion to the text: pieces of at most ``max_line_chars`` and
  short enough that their share of the segment's time fits ``max_cue_ms``, cut at the
  last space that fits. Text without spaces (Chinese, Japanese, a long word) is cut
  between grapheme clusters, never inside one. A piece is never shorter than
  ``MIN_PIECE_CHARS`` for the time limit alone, so a short text over a long silence
  stays one cue. Times are shared in proportion to the characters.

The text of a segment's cues joined (with a space where it was cut at one) is the
segment's text.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from specivo_speech.transcript import v1

MIN_PIECE_CHARS = 8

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
    if any(b <= a for a, b in zip(starts, starts[1:], strict=False)):
        return None  # words of no length at the cuts: share the time by length instead
    cuts = [positions[i] for i in firsts[1:]]
    texts = _slices(segment.text, cuts)
    ends = [*starts[1:], segment.end_ms]
    return list(zip(starts, ends, texts, strict=True))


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
        if words[i].end_ms - start_ms > limits.max_cue_ms or chars > limits.max_line_chars:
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
    if len(edges) - 1 > duration:  # less than a millisecond each: keep it whole
        return [(segment.start_ms, segment.end_ms, text)]
    starts = [segment.start_ms + duration * e // len(text) for e in edges[:-1]]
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
    cluster is cut: not before a combining mark, a variation selector or a joiner, not
    after a joiner, not between a pair of regional indicators or surrogates."""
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
    if after == _ZWJ or before == _ZWJ or unicodedata.category(after) in ("Mn", "Mc", "Me"):
        return False
    if _regional(before) and _regional(after):
        return _regional_run(text, i) % 2 == 0
    return not ("\ud800" <= before <= "\udbff")


def _regional(ch: str) -> bool:
    return "\U0001f1e6" <= ch <= "\U0001f1ff"


def _regional_run(text: str, i: int) -> int:
    """How many regional indicators come right before ``i``."""
    n = 0
    while i - n - 1 >= 0 and _regional(text[i - n - 1]):
        n += 1
    return n
