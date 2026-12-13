"""Take words out of a text and leave the rest as it was written.

The words are found in the text one by one, in order. Between them there may only be
spaces and punctuation; anything else means the words do not describe the text, and
``locate`` says so instead of guessing. Nothing is ever split or joined by a rule about a
language: a text without spaces (Thai, Chinese, Japanese) stays without them.

Punctuation between two words belongs to one of them: what stands before a space to the
word on its left, what stands after it to the word on its right, and without a space an
opening mark to the right, the rest to the left. It goes with its word. A mark that
stands alone between spaces, or joins two words (a hyphen, a slash, an apostrophe), goes
when a word next to it goes.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass

from specivo_speech.transcript.build import clean

_OPENING = frozenset({"Ps", "Pi"})
_OPENING_MARKS = frozenset("¿¡")
_JOINING = frozenset({"Pd", "Pc"})
_APOSTROPHES = frozenset("'’")
_JOINING_MARKS = frozenset("/&·・") | _APOSTROPHES


# Invisible characters that only join, part or turn what is around them. Any other (a tag
# character, say, which can spell a text nobody sees) is content.
_INVISIBLE = frozenset(
    "\u00ad\u061c\ufeff"  # soft hyphen, Arabic letter mark, byte order mark
    "\u200b\u200c\u200d\u200e\u200f\u2060"  # zero-width space and joiners, direction marks, word joiner
    "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"  # direction embeddings and isolates
)


def _is_content(char: str) -> bool:
    """A letter, mark, number or symbol: something said, not punctuation, space or an
    invisible joiner."""
    return not (char.isspace() or char in _INVISIBLE or unicodedata.category(char).startswith("P"))


def has_content(text: str) -> bool:
    return any(map(_is_content, text))


def _opens(char: str) -> bool:
    return unicodedata.category(char) in _OPENING or char in _OPENING_MARKS


def _joins(char: str) -> bool:
    return unicodedata.category(char) in _JOINING or char in _JOINING_MARKS


@dataclass(frozen=True)
class _Gap:
    """What stands between two words (or before the first, after the last)."""

    text: str
    left: str  # goes with the word before it
    right: str  # goes with the word after it
    spaced: bool

    @classmethod
    def of(cls, gap: str, quotes: int) -> _Gap:
        """``quotes``: how many straight quotation marks the text has before it."""
        spaces = [i for i, char in enumerate(gap) if char.isspace()]
        if spaces:
            return cls(gap, gap[: spaces[0]], gap[spaces[-1] + 1 :], True)
        cut = len(gap)
        while cut and _opens_after(gap[cut - 1], quotes + gap.count('"', 0, cut - 1)):
            cut -= 1
        return cls(gap, gap[:cut], gap[cut:], False)

    @property
    def joint(self) -> str:
        """The mark that joins the two words (``well-known``), or nothing."""
        return "" if self.spaced else next((char for char in self.text if _joins(char)), "")

    def after_kept(self) -> str:
        """What stays of it behind a kept word when the next word goes."""
        return self.left.rstrip(self._loose(self.left))

    def before_kept(self) -> str:
        """What stays of it before a kept word when the word before goes."""
        return self.right.lstrip(self._loose(self.right))

    def _loose(self, part: str) -> str:
        """The marks of ``part`` that mean nothing without the other word: before or after
        a space only a dash (``the boys' car`` keeps its apostrophe)."""
        return "".join(c for c in part if _joins(c) and (not self.spaced or unicodedata.category(c) == "Pd"))


def _opens_after(char: str, quotes: int) -> bool:
    """An opening mark; a straight quotation mark opens when an even number came before."""
    return quotes % 2 == 0 if char == '"' else _opens(char)


def _gaps(text: str, spans: Iterable[tuple[int, int]]) -> Iterator[_Gap]:
    """The gaps at these places of the text, in order (the quotation marks are counted once:
    a text can have tens of thousands of words)."""
    quotes = counted = 0
    for start, end in spans:
        quotes += text.count('"', counted, start)
        counted = start
        yield _Gap.of(text[start:end], quotes)


@dataclass(frozen=True)
class Located:
    """A text and its words' places in it."""

    words: tuple[str, ...]
    gaps: tuple[_Gap, ...]  # one more than the words

    def without(self, removed: Collection[int]) -> tuple[str, list[int]]:
        """The text without the words at these positions, and the positions that stay (an
        orphaned piece of a removed word goes too). No text when nothing said is left."""
        if not removed:
            return self._join(range(len(self.words))), list(range(len(self.words)))
        gone = self._with_orphans(removed)
        kept = [i for i in range(len(self.words)) if i not in gone]
        if not any(has_content(self.words[i]) for i in kept):
            return "", []
        return clean(self._join(kept)), kept

    def _with_orphans(self, removed: Collection[int]) -> set[int]:
        """Add the words that are only a part of a removed neighbour: punctuation timed as
        a word of its own, a combining mark or an ``'s``."""
        gone = set(removed)
        for i in range(1, len(self.words)):
            if i - 1 in gone and self._hangs_on_previous(i):
                gone.add(i)
        for i in range(len(self.words) - 2, -1, -1):
            if i + 1 in gone and self._leads_to_next(i):
                gone.add(i)
        return gone

    def _hangs_on_previous(self, i: int) -> bool:
        word = self.words[i]
        if not has_content(word):
            return not all(map(_opens, word))
        attached = not self.gaps[i].text
        return attached and (unicodedata.category(word[0]).startswith("M") or word[0] in _APOSTROPHES)

    def _leads_to_next(self, i: int) -> bool:
        word = self.words[i]
        return not has_content(word) and (all(map(_opens, word)) or all(map(_joins, word)))

    def _join(self, kept: Sequence[int]) -> str:
        parts: list[str] = []
        previous: int | None = None
        for i in kept:
            parts += (self._between(previous, i), self.words[i])
            previous = i
        if previous is not None:
            last = self.gaps[previous + 1]
            parts.append(last.text if previous == len(self.words) - 1 else last.after_kept())
        return "".join(parts)

    def _between(self, previous: int | None, i: int) -> str:
        """What stands before the kept word ``i``, after the kept word ``previous``."""
        before = self.gaps[i]
        if i == (0 if previous is None else previous + 1):
            return before.text
        if previous is None:
            return before.before_kept()
        after = self.gaps[previous + 1]
        spaced = after.spaced or before.spaced
        joint = after.joint if before.joint and not spaced else ""
        return after.after_kept() + (" " if spaced else joint) + before.before_kept()


def locate(text: str, words: Sequence[str]) -> Located | None:
    """Where the words are in the text; None when they are not all there in order, or
    when the text holds something said that is no word of the list."""
    ends = [0]
    starts: list[int] = []
    for word in words:
        start = text.find(word, ends[-1]) if word else -1
        if start < 0:
            return None
        starts.append(start)
        ends.append(start + len(word))
    starts.append(len(text))
    if any(has_content(text[end:start]) for end, start in zip(ends, starts, strict=True)):
        return None
    return Located(tuple(words), tuple(_gaps(text, zip(ends, starts, strict=True))))
