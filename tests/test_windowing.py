"""Recognize of audio longer than one model call: cut at pauses, recognise, join.

Synthetic "speech": tone bursts (one per word, each with its own frequency) separated
by short pauses over a faint noise floor. A fake recogniser names every burst that lies
wholly inside the chunk it gets and reports half a word when a burst is cut, so a cut
through a word shows up as a lost or broken word in the joined text.
"""

from __future__ import annotations

import asyncio
import io
import itertools
import wave

import numpy as np
import pytest

from specivo_speech.core.settings import ConfigurationError, RealtimeSettings
from specivo_speech.pipeline import windowing
from specivo_speech.realtime.service import (
    Recognition,
    RecognizeService,
    Word,
    join_recognitions,
)
from tests.test_realtime import URL, _assert_error, _client, _h, _make, create_key

SR = 16000


@pytest.fixture
def db_session(db):
    return db


@pytest.fixture
def recognize_key(north) -> str:
    return create_key(north, "phone", ["recognize"])


BASE_HZ = 300.0
STEP_HZ = 25.0


def _speech(total_secs: float, seed: int = 7) -> tuple[np.ndarray, list[tuple[float, float]]]:
    """Bursts of 0.15-0.7 s ("words") with pauses of 0.08-0.5 s; returns (pcm, word spans)."""
    rng = np.random.default_rng(seed)
    n = int(total_secs * SR)
    pcm = (0.002 * rng.standard_normal(n)).astype(np.float32)
    spans: list[tuple[float, float]] = []
    t = 0.3
    while True:
        dur = float(rng.uniform(0.15, 0.7))
        if t + dur > total_secs - 0.2:
            break
        a, b = int(t * SR), int((t + dur) * SR)
        freq = BASE_HZ + STEP_HZ * len(spans)
        tt = np.arange(b - a) / SR
        pcm[a:b] += (0.3 * np.sin(2 * np.pi * freq * tt)).astype(np.float32)
        spans.append((t, t + dur))
        t += dur + float(rng.uniform(0.08, 0.5))
    return pcm, spans


def _bursts(pcm: np.ndarray) -> list[tuple[int, int]]:
    """Sample spans where the signal is clearly above the noise floor."""
    hop = 80
    frames = len(pcm) // hop
    loud = np.array([np.max(np.abs(pcm[i * hop : (i + 1) * hop])) > 0.05 for i in range(frames)])
    spans, start = [], None
    for i, on in enumerate(loud):
        if on and start is None:
            start = i
        elif not on and start is not None:
            spans.append((start * hop, i * hop))
            start = None
    if start is not None:
        spans.append((start * hop, frames * hop))
    return spans


class BurstRecognizer:
    """Names each burst by its frequency; a burst touching a chunk edge is a broken word."""

    model_id = "gigaam-v4-ctc"

    def __init__(self) -> None:
        self.chunk_lengths: list[int] = []
        self.inputs: list[np.ndarray] = []

    def load(self) -> None:
        pass

    def recognize(self, pcm: np.ndarray, word_timestamps: bool, language=None) -> Recognition:
        self.chunk_lengths.append(len(pcm))
        self.inputs.append(pcm)
        words = []
        for a, b in _bursts(pcm):
            seg = pcm[a:b]
            spectrum = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
            freq = np.argmax(spectrum) * SR / len(seg)
            idx = round((freq - BASE_HZ) / STEP_HZ)
            broken = a < 80 or b > len(pcm) - 80
            name = f"w{idx}" + ("~" if broken else "")
            words.append(Word(name, a / SR, b / SR))
        text = " ".join(w.text for w in words)
        return Recognition(text=text, text_raw=text, words=words, words_raw=words)


# --- cut points ------------------------------------------------------------------


def test_short_audio_is_not_cut():
    pcm, _ = _speech(21.9)
    assert windowing.cut_points(pcm, 22.0, 6.0) == []
    assert len(windowing.split(pcm, 22.0, 6.0)) == 1


@pytest.mark.parametrize("seconds,seed", [(23.0, 1), (40.0, 2), (40.0, 3), (45.0, 4), (44.0, 5)])
def test_cuts_fall_into_pauses_and_windows_fit(seconds, seed):
    pcm, spans = _speech(seconds, seed)
    cuts = windowing.cut_points(pcm, 22.0, 6.0)
    assert cuts, "audio longer than a window must be cut"
    bounds = [0, *cuts, len(pcm)]
    for a, b in itertools.pairwise(bounds):
        assert 0 < b - a <= 22.0 * SR
    for cut in cuts:
        t = cut / SR
        assert not any(s - 0.01 < t < e + 0.01 for s, e in spans), f"cut at {t:.2f}s inside a word"


def test_split_covers_the_input_without_gap_or_overlap():
    pcm, _ = _speech(40.0)
    chunks = windowing.split(pcm, 22.0, 6.0)
    assert len(chunks) == 2
    assert np.array_equal(np.concatenate([c for _, c in chunks]), pcm)
    assert chunks[0][0] == 0
    assert chunks[1][0] == len(chunks[0][1])


def test_even_audio_is_cut_in_equal_halves():
    pcm = np.zeros(40 * SR, dtype=np.float32)
    cuts = windowing.cut_points(pcm, 22.0, 6.0)
    assert len(cuts) == 1 and abs(cuts[0] - 20 * SR) <= 200


@pytest.mark.parametrize("seconds,windows", [(22.5, 2), (40.0, 2), (44.0, 3), (45.0, 3)])
def test_window_count_leaves_room_for_the_cuts(seconds, windows):
    pcm, _ = _speech(seconds)
    assert len(windowing.split(pcm, 22.0, 6.0)) == windows


# --- service: windows joined -------------------------------------------------------


def test_short_audio_goes_to_the_model_unchanged():
    rec = BurstRecognizer()
    svc = RecognizeService(rec)
    pcm, _ = _speech(8.0)
    result = svc.recognize_windows(pcm, True)
    assert len(rec.inputs) == 1 and rec.inputs[0] is pcm
    assert result == rec.recognize(pcm, True)


@pytest.mark.parametrize("seed", [2, 3, 8, 9])
def test_no_word_lost_or_broken_at_the_seam(seed):
    rec = BurstRecognizer()
    svc = RecognizeService(rec)
    pcm, spans = _speech(40.0, seed)
    result = svc.recognize_windows(pcm, True)

    assert len(rec.chunk_lengths) == 2
    assert all(17 * SR <= n <= 22 * SR for n in rec.chunk_lengths)
    assert result.text_raw is not None
    assert result.text_raw.split() == [f"w{i}" for i in range(len(spans))]
    assert "~" not in result.text
    # word times are on the timeline of the whole input
    for w, (s, e) in zip(result.words, spans, strict=False):
        assert abs(w.start - s) < 0.02 and abs(w.end - e) < 0.02


def test_join_shifts_word_times_and_skips_empty_text():
    a = Recognition("Find.", "find", [Word("Find.", 0.1, 0.5)], [Word("find", 0.1, 0.5)])
    empty = Recognition("", "")
    b = Recognition("Notes.", "notes", [Word("Notes.", 0.2, 0.6)], [Word("notes", 0.2, 0.6)])
    joined = join_recognitions([(0.0, a), (20.0, empty), (30.0, b)])
    assert joined.text == "Find. Notes." and joined.text_raw == "find notes"
    assert joined.words[1] == Word("Notes.", 30.2, 30.6)
    assert joined.words_raw[1] == Word("notes", 30.2, 30.6)


# --- endpoint ---------------------------------------------------------------------


def _wav_of(pcm: np.ndarray, rate: int = 8000) -> bytes:
    step = SR // rate
    samples = (np.clip(pcm[::step], -1, 1) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


async def test_forty_second_phone_phrase_is_recognised_in_windows(db_session, recognize_key):
    rec = BurstRecognizer()
    app, _ = _make(db_session, rec)
    pcm, spans = _speech(40.0, 3)
    async with _client(app) as c:
        resp = await c.post(f"{URL}?text=raw&words=true", content=_wav_of(pcm), headers=_h(recognize_key))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["audio"]["duration_ms"] == 40_000
    assert len(rec.chunk_lengths) == 2
    assert body["text_raw"].split() == [f"w{i}" for i in range(len(spans))]
    assert body["words"][-1]["end_ms"] > 30_000


async def test_longer_than_45_seconds_is_refused(db_session, recognize_key):
    rec = BurstRecognizer()
    app, _ = _make(db_session, rec)
    pcm, _ = _speech(46.0)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav_of(pcm), headers=_h(recognize_key))
    _assert_error(resp, 413, "too_large")
    assert "limit of 45s" in resp.json()["error"]["message"]
    assert rec.chunk_lengths == []


async def test_windows_after_the_deadline_are_skipped(db_session, recognize_key):
    class Slow(BurstRecognizer):
        def recognize(self, pcm, word_timestamps, language=None):
            import time

            time.sleep(1.0)
            return super().recognize(pcm, word_timestamps)

    rec = Slow()
    app, service = _make(db_session, rec, deadline_secs=0.6, long_deadline_secs=0.6)
    pcm, _ = _speech(40.0)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav_of(pcm), headers=_h(recognize_key))
        _assert_error(resp, 504, "deadline_exceeded")
        for _ in range(60):
            if not service.gate.busy:
                break
            await asyncio.sleep(0.05)
    assert not service.gate.busy
    assert len(rec.chunk_lengths) == 1  # the second window never ran


async def test_long_audio_gets_the_long_deadline_short_audio_keeps_its_own(db_session, recognize_key):
    class Slow(BurstRecognizer):
        def recognize(self, pcm, word_timestamps, language=None):
            import time

            time.sleep(0.4)
            return super().recognize(pcm, word_timestamps)

    app, service = _make(db_session, Slow(), deadline_secs=0.3, long_deadline_secs=5.0)
    long_pcm, _ = _speech(40.0)
    short_pcm, _ = _speech(5.0)
    async with _client(app) as c:
        ok = await c.post(URL, content=_wav_of(long_pcm), headers=_h(recognize_key))
        assert ok.status_code == 200, ok.text
        short = await c.post(URL, content=_wav_of(short_pcm), headers=_h(recognize_key))
        _assert_error(short, 504, "deadline_exceeded")
        assert "within 0.3s" in short.json()["error"]["message"]
        while service.gate.busy:  # let the abandoned recognition finish
            await asyncio.sleep(0.05)


# --- configuration -----------------------------------------------------------------


def test_limits_validated():
    assert RealtimeSettings().max_seconds == 45.0
    assert RealtimeSettings().window_secs == 22.0
    with pytest.raises(ConfigurationError):
        RealtimeSettings(RECOGNIZE_MAX_SECONDS=61)
    with pytest.raises(ConfigurationError):
        RealtimeSettings(RECOGNIZE_WINDOW_SECONDS=26)
    with pytest.raises(ConfigurationError):
        RealtimeSettings(RECOGNIZE_WINDOW_SECONDS=5)
