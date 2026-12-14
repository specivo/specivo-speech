"""``transcript.retime`` over generated recordings: no word said in an edited range is
anywhere in the new document, unless its segment is flagged and named by the warning.

Each case knows what was really said when. The transcript made from it is as wrong as the
engines' are: segments overlap, an aligner leaves words untimed and shortens the segment to
those it timed, times are clamped to a moment at an edge, segments without word times are up
to ``AROUND_MS`` off, and ``text_raw`` holds words of the neighbours.

``RETIME_CASES=50000 pytest tests/test_retime_property.py`` runs more of them (the first
``RETIME_SEED`` is 0)."""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from random import Random
from typing import Any

from specivo_speech.transcript import v1
from specivo_speech.transcript.retime import AROUND_MS, CHUNK_MS
from tests.test_retime import _document, _run
from tests.test_retime import _segment as _raw_segment

CASES = int(os.environ.get("RETIME_CASES", "400"))
FIRST = int(os.environ.get("RETIME_SEED", "0"))
# The digits of a word's number in each script, behind a letter that starts every word: no
# word is a part of another, or of two others side by side.
SCRIPTS = {"en": ("W", "abcdefghij"), "th": ("ส", "กขคงจฉชซญด"), "zh": ("我", "一二三四五六七八九十")}
MARKS = ("", "", "", ",", ".", "!", "'")


@dataclass
class _Said:
    """One word as it was said, and the time the transcript gives it."""

    name: str
    start: int
    end: int
    shown: tuple[int, int] | None = None  # None: untimed


@dataclass
class _Heard:
    """One segment of the old transcript."""

    words: list[_Said]
    language: str
    start: int = 0
    end: int = 0
    timing: str = "full"  # full, some, none
    text: str = ""
    raw: list[str] = field(default_factory=list)


def _says(rng: Random, language: str, numbers: Counter[str], start: int, end: int) -> list[_Said]:
    first, digits = SCRIPTS[language]
    said, at = [], start + rng.randint(0, 300)
    for _ in range(rng.randint(1, 7)):
        length = rng.randint(20, 450)
        if at + length > end:
            break
        numbers["n"] += 1
        said.append(_Said(first + "".join(digits[int(d)] for d in f"{numbers['n']:04}"), at, at + length))
        at += length + rng.choice((0, 0, rng.randint(1, 200), rng.randint(500, 2000)))
    return said


def _time_words(rng: Random, heard: _Heard) -> None:
    """What an aligner makes of it; the segment is then as long as its timed words."""
    for word in heard.words:
        word.shown = (word.start, word.end)
        if heard.timing == "some" and rng.random() < 0.5:
            word.shown = None
    for word in (heard.words[0], heard.words[-1]):  # clamped to the chunk's edge
        if word.shown and rng.random() < 0.25:
            at = rng.choice((word.start, word.end))
            word.shown = (at, at)
    timed = [w.shown for w in heard.words if w.shown]
    if timed:
        heard.start, heard.end = timed[0][0], max(timed[-1][1], timed[0][0] + 1)
    else:  # nothing timed: as it was recognised
        heard.timing = "none"


def _hears(rng: Random, language: str, said: list[_Said]) -> _Heard:
    heard = _Heard(said, language, said[0].start, said[-1].end, timing=rng.choice(("full", "some", "some", "none")))
    if heard.timing != "none":
        _time_words(rng, heard)
    if heard.timing == "none":  # the recogniser's own bounds, a little off
        for word in said:
            word.shown = None
        heard.start += rng.randint(0, min(AROUND_MS, said[0].end - said[0].start))
        heard.end = max(heard.start + 1, heard.end - rng.randint(0, AROUND_MS))
    gap = " " if language == "en" else ""
    heard.text = gap.join(w.name + rng.choice(MARKS) for w in said)
    heard.raw = [w.name.lower() for w in said]
    return heard


def _recording(rng: Random) -> list[_Heard]:
    """Chunk by chunk, up to three segments in each that may overlap."""
    numbers: Counter[str] = Counter()
    found: list[_Heard] = []
    at = 0
    for _ in range(rng.randint(1, 4)):
        end = at + rng.choice((3000, 8000, CHUNK_MS))
        for _ in range(rng.randint(1, 3)):
            language = rng.choice(tuple(SCRIPTS))
            said = _says(rng, language, numbers, rng.randint(at, end - 1000), end)
            if said:
                found.append(_hears(rng, language, said))
        at = end + rng.choice((0, 0, 700))
    found.sort(key=lambda h: (h.start, h.end))
    for one, other in zip(found, found[1:], strict=False):  # the raw text bleeds both ways
        if rng.random() < 0.5:
            one.raw.append(other.raw[0])
        if rng.random() < 0.5:
            other.raw.insert(0, one.raw[-1])
    return found


def _ranges(rng: Random, said: list[_Said], end: int) -> list[tuple[str, int, int]]:
    """Ranges over some of the words (exactly, or with a margin), in order and apart."""
    spans = []
    for word in rng.sample(said, min(len(said), rng.randint(1, 4))):
        margin = rng.choice((0, 0, 50, 300))
        spans.append((max(0, word.start - margin), min(end, word.end + margin)))
    merged: list[tuple[int, int]] = []
    for start, stop in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(stop, merged[-1][1]))
        else:
            merged.append((start, stop))
    return [(rng.choice(("silence", "beep", "cut")), *span) for span in merged]


def _old(rng: Random, recording: list[_Heard]) -> dict[str, Any]:
    segments = []
    for heard in recording:
        words = [
            {"w": w.name, "start_ms": w.shown[0], "end_ms": w.shown[1], "conf": 0.5} for w in heard.words if w.shown
        ]
        segments.append(
            _raw_segment(heard.start, heard.end, heard.text, words or None, language=heard.language,
                         speaker=rng.choice((None, "S1", "S2")), text_raw=" ".join(heard.raw))
        )  # fmt: skip
    return _document(*segments)


def _found_in(new: dict[str, Any], name: str) -> tuple[set[int], bool]:
    """The segments whose ``text`` holds the word, and whether anything else does."""
    segments = {s["id"] for s in new["segments"] if name in s["text"]}
    without = {**new, "segments": [{**s, "text": ""} for s in new["segments"]]}
    return segments, name.lower() in json.dumps(without, ensure_ascii=False).lower()


def _check(seed: int, seen: Counter[str]) -> None:
    rng = Random(seed)
    recording = _recording(rng)
    said = [w for heard in recording for w in heard.words]
    if not said:
        return
    end = max(w.end for w in said) + rng.choice((0, 400, 5000))
    ranges = _ranges(rng, said, end)
    new = _run(_old(rng, recording), *ranges, source_ms=end).document
    flagged = {s["id"] for s in new["segments"] if v1.EDITED_RANGE_OVERLAP in s["flags"]}
    warned = {i for w in new["warnings"] if w["code"] == v1.TEXT_NOT_TRIMMED for i in w["segment_ids"]}
    assert flagged == warned, seed
    for heard in recording:
        gone = [w for w in heard.words if any(start < w.end and w.start < stop for _, start, stop in ranges)]
        for word in heard.words:
            where, elsewhere = _found_in(new, word.name)
            hidden = word in gone
            assert not (hidden and elsewhere), (seed, word)
            assert not hidden or where <= flagged, (seed, word)
            seen["hidden"] += hidden
            seen["flagged"] += hidden and bool(where)
            # and not more than needed: with every word timed nothing is flagged or lost
            if heard.timing == "full":
                assert not where & flagged, (seed, word)
                moments = any(w.shown and w.shown[0] == w.shown[1] for w in heard.words)
                assert hidden or where or moments, (seed, word)
    seen["cases"] += 1


def test_nothing_said_in_a_range_is_left_without_a_flag() -> None:
    seen: Counter[str] = Counter()
    for seed in range(FIRST, FIRST + CASES):
        _check(seed, seen)
    print(dict(seen))
    assert seen["cases"] > CASES * 0.9
    assert seen["hidden"] > seen["flagged"] > CASES / 10  # both ways are met
