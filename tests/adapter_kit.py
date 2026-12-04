"""The adapter test kit: what every stage adapter must pass, with a fake or tiny model.

An adapter's tests run it through these checks (``tests/test_adapters.py`` does it for
every adapter in ``engines``; a third-party adapter can do the same):

- **protocol shape:** ``info()`` is an ``AdapterInfo``; the adapter is ``Loadable``; a
  stage method takes ``ctx`` and returns only ``stages.types``;
- **time bounds:** every time is a whole millisecond on the audio's timeline, inside the
  audio (a recogniser's segments inside their chunk), start before end, in order;
- **one answer per input:** a recogniser yields exactly one item per chunk given, also
  for a subset of chunks; a language identifier answers once per chunk, with the
  chunk's times, within the candidates; an aligner returns as many segments as it got,
  in order;
- **stops:** a recogniser that works in batches calls ``ctx.check()`` before each batch,
  and a stop request (``StageStopped``) ends it;
- **no network:** any connection or name lookup while the stage runs fails the test;
- **no text in logs:** no word of the text it recognised or aligned appears in a log
  record (any logger, any level).

``no_network`` replaces three functions of ``socket`` with ones that raise at once: they
never call the originals, so nothing can recurse through them.
"""

from __future__ import annotations

import logging
import re
import socket
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from specivo_speech.stages.errors import StageStopped
from specivo_speech.stages.protocols import Loadable
from specivo_speech.stages.types import (
    AdapterInfo,
    AudioRef,
    Chunk,
    DiarizeOptions,
    LanguageSpan,
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
    Region,
    Turn,
    VadOptions,
    Word,
)


class NetworkUsed(AssertionError):
    """An adapter opened a connection or looked up a name while a stage ran."""


@dataclass
class KitContext:
    """A ``StageContext`` that counts safe points and progress. ``stop_after``: the check
    after that many raises ``StageStopped`` (None: never)."""

    scratch_dir: Path
    job_id: str = "kit"
    deadline: float | None = None
    stop_after: int | None = None
    checks: int = 0
    reports: list[float] = field(default_factory=list)

    def check(self) -> None:
        self.checks += 1
        if self.stop_after is not None and self.checks > self.stop_after:
            raise StageStopped("stop requested")

    def cancelled(self) -> bool:
        return self.stop_after is not None and self.checks >= self.stop_after

    def report(self, progress: float) -> None:
        assert 0.0 <= progress <= 1.0, f"progress out of range: {progress}"
        self.reports.append(progress)


def _refuse(*args: object, **kwargs: object) -> None:
    raise NetworkUsed("an adapter used the network")


@contextmanager
def no_network(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    with monkeypatch.context() as patch:
        patch.setattr(socket.socket, "connect", _refuse)
        patch.setattr(socket.socket, "connect_ex", _refuse)
        patch.setattr(socket, "getaddrinfo", _refuse)
        yield


_WORD = re.compile(r"\w{4,}", re.UNICODE)


def assert_no_text_logged(caplog: pytest.LogCaptureFixture, texts: Sequence[str]) -> None:
    words = {w.lower() for text in texts for w in _WORD.findall(text)}
    for record in caplog.records:
        message = record.getMessage().lower()
        leaked = sorted(w for w in words if w in message)
        assert not leaked, f"text in a log record of {record.name}: {leaked}"


def check_adapter(adapter: object) -> None:
    assert isinstance(adapter.info(), AdapterInfo)  # ty: ignore[missing-attribute]
    assert isinstance(adapter, Loadable), "an adapter is Loadable (load, unload)"


def _check_ms(*values: int) -> None:
    for v in values:
        assert isinstance(v, int) and not isinstance(v, bool), f"not whole milliseconds: {v!r}"


def _check_words(words: tuple[Word, ...] | None, lo: int, hi: int) -> None:
    if words is None:
        return
    last = lo
    for w in words:
        assert isinstance(w, Word)
        _check_ms(w.start_ms, w.end_ms)
        assert lo <= w.start_ms <= w.end_ms <= hi, f"word outside [{lo}, {hi}]: {w}"
        assert w.start_ms >= last, "words out of order"
        last = w.start_ms
        assert w.conf is None or 0.0 <= w.conf <= 1.0


def _check_segment(segment: RecSegment, lo: int, hi: int) -> None:
    assert isinstance(segment, RecSegment)
    _check_ms(segment.start_ms, segment.end_ms)
    assert lo <= segment.start_ms <= segment.end_ms <= hi, f"segment outside [{lo}, {hi}]"
    assert (segment.words is None) == (segment.word_source is None), "word_source says who timed the words"
    assert segment.confidence is None or 0.0 <= segment.confidence <= 1.0
    _check_words(segment.words, lo, hi)


def run_vad(
    adapter: object,
    audio: AudioRef,
    ctx: KitContext,
    monkeypatch: pytest.MonkeyPatch,
    options: VadOptions | None = None,
) -> list[Region]:
    check_adapter(adapter)
    with no_network(monkeypatch):
        regions = adapter.detect(audio, options or VadOptions(), ctx=ctx)  # ty: ignore[missing-attribute]
    last_end = 0
    for r in regions:
        assert isinstance(r, Region)
        _check_ms(r.start_ms, r.end_ms)
        assert 0 <= r.start_ms < r.end_ms <= audio.duration_ms
        assert r.start_ms >= last_end, "regions overlap or are out of order"
        last_end = r.end_ms
    return list(regions)


def run_recognizer(
    adapter: object,
    audio: AudioRef,
    chunks: Sequence[Chunk],
    ctx: KitContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    options: RecognizeOptions | None = None,
) -> list[RecognizedChunk]:
    check_adapter(adapter)
    assert isinstance(adapter.capabilities(), RecognizerCapabilities)  # ty: ignore[missing-attribute]
    by_index = {c.index: c for c in chunks}
    caplog.set_level(logging.DEBUG)
    with no_network(monkeypatch):
        items = list(adapter.recognize(audio, chunks, options or RecognizeOptions(), ctx=ctx))  # ty: ignore[missing-attribute]
    seen = [item.chunk_index for item in items]
    assert sorted(seen) == sorted(by_index), "one item per chunk given, no more"
    for item in items:
        assert isinstance(item, RecognizedChunk)
        chunk = by_index[item.chunk_index]
        for segment in item.segments:
            assert segment.chunk_index == item.chunk_index
            _check_segment(segment, chunk.start_ms, chunk.end_ms)
    assert ctx.checks >= 1 or not chunks, "a recogniser calls ctx.check() before its batches"
    assert_no_text_logged(caplog, [s.text for item in items for s in item.segments])
    return items


def check_recognizer_stops(adapter: object, audio: AudioRef, chunks: Sequence[Chunk], tmp: Path) -> None:
    """With a stop requested at the first safe point, nothing is recognised."""
    ctx = KitContext(scratch_dir=tmp, stop_after=0)
    with pytest.raises(StageStopped):
        list(adapter.recognize(audio, chunks, RecognizeOptions(), ctx=ctx))  # ty: ignore[missing-attribute]


def run_identifier(
    adapter: object,
    audio: AudioRef,
    chunks: Sequence[Chunk],
    candidates: Sequence[str] | None,
    ctx: KitContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> list[LanguageSpan]:
    check_adapter(adapter)
    caplog.set_level(logging.DEBUG)
    with no_network(monkeypatch):
        spans = adapter.identify(audio, chunks, candidates, ctx=ctx)  # ty: ignore[missing-attribute]
    by_index = {c.index: c for c in chunks}
    assert sorted(s.chunk_index for s in spans) == sorted(by_index), "one span per chunk given"
    for span in spans:
        assert isinstance(span, LanguageSpan)
        chunk = by_index[span.chunk_index]
        assert (span.start_ms, span.end_ms) == (chunk.start_ms, chunk.end_ms)
        assert span.confidence is None or 0.0 <= span.confidence <= 1.0
        named = [span.language, *(s.language for s in span.scores)]
        assert not candidates or all(code in candidates for code in named), "answers only among the candidates"
        assert all(0.0 <= s.confidence <= 1.0 for s in span.scores)
    assert ctx.checks >= 1 or not chunks, "an identifier calls ctx.check() between chunks"
    return list(spans)


def run_aligner(
    adapter: object,
    audio: AudioRef,
    segments: Sequence[RecSegment],
    language: str,
    ctx: KitContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> list[RecSegment]:
    check_adapter(adapter)
    caplog.set_level(logging.DEBUG)
    with no_network(monkeypatch):
        out = list(adapter.align(audio, segments, language, ctx=ctx))  # ty: ignore[missing-attribute]
    assert len(out) == len(segments), "as many segments as given"
    for before, after in zip(segments, out, strict=True):
        assert after.chunk_index == before.chunk_index and after.text == before.text, "same segments, same order"
        _check_segment(after, 0, audio.duration_ms)
        assert after.words is None or after.word_source == "aligned"
    assert_no_text_logged(caplog, [s.text for s in segments])
    return out


def run_diarizer(
    adapter: object,
    audio: AudioRef,
    ctx: KitContext,
    monkeypatch: pytest.MonkeyPatch,
    options: DiarizeOptions | None = None,
) -> list[Turn]:
    check_adapter(adapter)
    with no_network(monkeypatch):
        turns = list(adapter.diarize(audio, options or DiarizeOptions(), ctx=ctx))  # ty: ignore[missing-attribute]
    last = 0
    for t in turns:
        assert isinstance(t, Turn)
        _check_ms(t.start_ms, t.end_ms)
        assert 0 <= t.start_ms < t.end_ms <= audio.duration_ms
        assert re.fullmatch(r"S[1-9]\d*", t.speaker), f"speaker label {t.speaker!r}"
        assert t.start_ms >= last, "turns out of order"
        last = t.start_ms
    return turns
