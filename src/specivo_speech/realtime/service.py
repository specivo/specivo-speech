"""Recognition service: one pinned model, one recognition at a time, bounded waiting.

A worker pins several models (``realtime.pinned``), each with a service of its own. The
service holds the loaded recogniser and a gate. The gate admits one request to
the model at a time; at most ``max_waiting`` others may wait, each for at most
``wait_secs``. Anything beyond that is refused at once (``busy``), so nothing queues
without bound. The model runs in a worker thread so the event loop stays free.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from specivo_speech.pipeline import windowing
from specivo_speech.registry import catalogue
from specivo_speech.registry.catalogue import ModelEntry

log = logging.getLogger("realtime.service")


@dataclass(frozen=True)
class Word:
    text: str
    start: float  # seconds
    end: float


@dataclass(frozen=True)
class Recognition:
    text: str  # punctuated
    text_raw: str | None  # plain lower-case; None when the model has no plain form
    words: list[Word] = field(default_factory=list)  # from the punctuated head
    words_raw: list[Word] = field(default_factory=list)  # from the plain head
    language: str | None = None  # the language recognised (detected when none was given)


class Recognizer(Protocol):
    model_id: str

    def load(self) -> None: ...

    def recognize(self, pcm: np.ndarray, word_timestamps: bool, language: str | None = None) -> Recognition:
        """``language`` None: the model's own, or detected by a model that detects it."""
        ...


def known_model(model_id: str) -> bool:
    """The catalogue (with the deployment's overlay) has ``model_id``."""
    from specivo_speech.core.settings import load_engine_settings

    return catalogue.cached(load_engine_settings().models_overlay_dir).get(model_id) is not None


def recognize_capable(model_id: str) -> bool:
    """The catalogue has ``model_id`` and allows it on the synchronous path."""
    try:
        model_entry(model_id)
    except ValueError:
        return False
    return True


def model_entry(model_id: str) -> ModelEntry:
    """The catalogue entry of ``model_id`` (with the deployment's overlay); ValueError
    when it is unknown or not allowed on the synchronous path (capability ``recognize``)."""
    from specivo_speech.core.settings import load_engine_settings

    spec = catalogue.cached(load_engine_settings().models_overlay_dir).get(model_id)
    if spec is None:
        raise ValueError(f"unknown model '{model_id}'")
    if spec.kind != "recognizer" or not spec.capability("recognize", False):
        raise ValueError(f"model '{model_id}' is not allowed for recognize (capability `recognize`)")
    return spec


class Busy(Exception):
    pass


class Abandoned(Exception):
    """The caller was already answered; the remaining windows were not recognised."""


# Audio up to this long goes to the model in one call, as before windowing existed.
# GigaAM's short form takes about 25 s; a longer input is cut at pauses into windows of
# at most this length (see specivo_speech.pipeline.windowing).
DEFAULT_WINDOW_SECS = 22.0
# Where a cut may go: the quietest point of this many seconds before the window end.
DEFAULT_SEARCH_SECS = 6.0


def join_recognitions(parts: list[tuple[float, Recognition]]) -> Recognition:
    """Join per-window results; word times move by each window's offset (seconds)."""
    if len(parts) == 1 and parts[0][0] == 0:
        return parts[0][1]

    def shifted(words: list[Word], offset: float) -> list[Word]:
        return [Word(w.text, w.start + offset, w.end + offset) for w in words]

    raw = None if any(r.text_raw is None for _, r in parts) else " ".join(r.text_raw for _, r in parts if r.text_raw)
    return Recognition(
        text=" ".join(r.text for _, r in parts if r.text),
        text_raw=raw,
        words=[w for off, r in parts for w in shifted(r.words, off)],
        words_raw=[w for off, r in parts for w in shifted(r.words_raw, off)],
        language=parts[0][1].language,
    )


class DeadlineExceeded(Exception):
    """The caller's deadline passed while the model ran. ``finished`` (when set) resolves
    to the milliseconds the abandoned recognition really took, once its thread ends."""

    def __init__(self, wait_ms: int = 0, inference_ms: int = 0, finished: asyncio.Future[int] | None = None) -> None:
        super().__init__("deadline exceeded")
        self.wait_ms, self.inference_ms = wait_ms, inference_ms
        self.finished = finished


def _abandoned_done(task: asyncio.Future, finished: asyncio.Future[int], ms: int, request_id: str | None) -> None:
    """The abandoned recognition's thread ended after ``ms``: say so in the log (a slow
    model shows there and not only as deadline_exceeded), and resolve ``finished``. A task
    cancelled (the worker stopping) did not measure the compute: ``finished`` is cancelled.
    A recognition that ended in an error still ran: it resolves too."""
    if finished.done():
        return
    if task.cancelled():
        finished.cancel()
        return
    log.warning("request %s: abandoned recognition finished after %d ms", request_id or "-", ms)
    finished.set_result(ms)


class Gate:
    def __init__(self, max_waiting: int, wait_secs: float) -> None:
        self._sem = asyncio.Semaphore(1)
        self._max_waiting = max_waiting
        self._wait_secs = wait_secs
        self._waiting = 0

    @property
    def waiting(self) -> int:
        return self._waiting

    async def acquire(self, deadline: float) -> None:
        """Take the model or raise Busy. ``deadline`` is a loop.time() value."""
        if not self._sem.locked():
            await self._sem.acquire()
            return
        if self._waiting >= self._max_waiting:
            raise Busy()
        self._waiting += 1
        try:
            timeout = min(self._wait_secs, max(0.0, deadline - asyncio.get_running_loop().time()))
            await asyncio.wait_for(self._sem.acquire(), timeout)
        except TimeoutError as exc:
            raise Busy() from exc
        finally:
            self._waiting -= 1

    @property
    def busy(self) -> bool:
        return self._sem.locked()

    async def try_acquire(self) -> bool:
        """Take the model only if it is free right now; never waits, never queues.

        ``Semaphore.acquire`` returns without suspending when the semaphore is not
        locked, so nothing can slip in between the check and the take.
        """
        if self._sem.locked():
            return False
        await self._sem.acquire()
        return True

    def release(self) -> None:
        self._sem.release()


# Warm-up input lengths (seconds), clipped to the request limit: typical short phrases
# and the long end of the allowed range.
WARM_UP_SECONDS = (2.0, 8.0, 20.0)


def warm_up_signal(seconds: float, sample_rate: int = 16000) -> np.ndarray:
    """Deterministic speech-like noise: band-limited, with a syllable-rate envelope."""
    rng = np.random.default_rng(1234)
    n = int(seconds * sample_rate)
    x = rng.standard_normal(n + 64)
    band = np.convolve(x, np.ones(4) / 4, mode="valid")[:n] - np.convolve(x, np.ones(64) / 64, mode="valid")[:n]
    t = np.arange(n) / sample_rate
    envelope = 0.5 * (1.0 + np.sin(2 * np.pi * 3.0 * t))
    return (0.1 * band * envelope).astype(np.float32)


# Keep-warm input: the warm-up signal, as long as a typical short phrase.
KEEP_WARM_SECONDS = 2.0


def _keep_warm_signal() -> np.ndarray:
    return warm_up_signal(KEEP_WARM_SECONDS)


def _wav_bytes(pcm: np.ndarray, sample_rate: int = 16000) -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes((np.clip(pcm, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


# Keep-warm decode input: 0.5 s of the warm-up signal as 16 kHz mono 16-bit WAV, in memory.
_KEEP_WARM_WAV = _wav_bytes(warm_up_signal(0.5))


class RecognizeService:
    def __init__(
        self,
        recognizer: Recognizer,
        max_waiting: int = 2,
        wait_secs: float = 2.0,
        max_seconds: float = 45.0,
        window_secs: float = DEFAULT_WINDOW_SECS,
        search_secs: float = DEFAULT_SEARCH_SECS,
    ) -> None:
        self.recognizer = recognizer
        self.max_seconds = max_seconds
        self.window_secs = window_secs
        self.search_secs = search_secs
        self.gate = Gate(max_waiting, wait_secs)
        # The other pinned models' services: a keep-warm round waits while any of them
        # recognises, so it never competes with a request for the CPU.
        self.peers: list[RecognizeService] = []
        # Shared by the pinned models: one keep-warm decode at a time (the decode path
        # does not depend on the model), so keep-warm never holds more than one slot.
        self.keep_warm_decode_lock = asyncio.Lock()
        self._ready = threading.Event()
        self.load_error: str | None = None
        # time.monotonic() when the model last finished a recognition of any kind
        self._last_used = time.monotonic()

    @property
    def model_ids(self) -> list[str]:
        return [self.recognizer.model_id]

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def load_and_warm_up(self) -> None:
        """Load the model and run the request path once per shape before reporting ready.

        One recognition of a second of zeros left one-time costs to the first real
        request: the first ffmpeg decode, the decoding path without word times, and the
        first input of each size. See ``warm_up``.
        """
        try:
            t0 = time.monotonic()
            self.recognizer.load()
            t_load = time.monotonic() - t0
            self.warm_up()
            self._last_used = time.monotonic()
            log.info(
                "Model %s loaded in %.1fs and warmed up in %.1fs",
                self.recognizer.model_id,
                t_load,
                time.monotonic() - t0 - t_load,
            )
            self._ready.set()
        except Exception as exc:  # reported by the health endpoint
            self.load_error = f"{type(exc).__name__}: {exc}"
            log.exception("Model %s failed to load", self.recognizer.model_id)

    def warm_up(self) -> None:
        """Exercise everything a request touches, with throw-away synthetic audio.

        - the in-memory ffprobe/ffmpeg decode (first exec of the binaries and libraries);
        - recognitions of speech-like noise (not silence: an all-zero input can take
          shortcuts in feature extraction and decoding) at several lengths across the
          allowed range, because shape-dependent work (kernel selection, positional
          tables, buffers) happens on the first input of a size;
        - both values of ``word_timestamps`` (they take different decoding paths).

        Results are discarded; the model holds no state between calls.
        """
        from specivo_speech.realtime import audio

        audio.decode(_wav_bytes(warm_up_signal(1.0)))
        limit = min(self.max_seconds, self.window_secs)
        lengths = [s for s in WARM_UP_SECONDS if s <= limit] or [limit]
        for i, seconds in enumerate(lengths):
            signal = warm_up_signal(seconds)
            self.recognizer.recognize(signal, word_timestamps=False)
            if i == 0:
                self.recognizer.recognize(signal, word_timestamps=True)

    def mark_ready(self) -> None:
        self._ready.set()

    @property
    def idle_secs(self) -> float:
        """Seconds since the model last finished a recognition (request or keep-warm)."""
        return time.monotonic() - self._last_used

    async def keep_warm_once(self, decode_slots: asyncio.Semaphore | None = None) -> bool:
        """One keep-warm round: the decode path, then a short throw-away recognition.

        Both are touched because both go cold when idle: the model's memory, and the
        ffprobe/ffmpeg binaries and libraries a request starts (measured on the CPU
        server after 15 idle minutes: decode 2166 ms instead of about 170).

        The decode does not take the recognition gate, as for a request, but uses one of
        the request decode slots, and only if one is free. The recognition takes the gate
        without waiting and without using the waiting room, so it never refuses a
        request; a request arriving meanwhile waits on the gate as usual, for about one
        short inference. Returns True when the recognition ran.
        """
        if not self.ready or self.gate.busy or any(p.gate.busy for p in self.peers):
            return False  # a request is using this model or another one (and has just decoded)
        decode = await self._keep_warm_decode(decode_slots)
        if not await self.gate.try_acquire():
            return False
        t0 = time.monotonic()
        try:
            await asyncio.to_thread(self.recognizer.recognize, _keep_warm_signal(), False)
        finally:
            self._last_used = time.monotonic()
            self.gate.release()
        log.debug("keep-warm round: decode %s, recognition %d ms", decode, int((time.monotonic() - t0) * 1000))
        return True

    async def _keep_warm_decode(self, decode_slots: asyncio.Semaphore | None) -> str:
        """Run the request decode path on a tiny in-memory WAV. Returns a log fragment.

        Same function, whitelists and limits as a request; the result is discarded and
        nothing touches the disk. Skipped when every decode slot is taken (requests are
        decoding, so it is warm anyway) or another pinned model's keep-warm is decoding; a
        failure is logged and the round goes on.
        """
        if (decode_slots is not None and decode_slots.locked()) or self.keep_warm_decode_lock.locked():
            return "skipped"
        async with self.keep_warm_decode_lock:
            return await self._keep_warm_decode_now(decode_slots)

    async def _keep_warm_decode_now(self, decode_slots: asyncio.Semaphore | None) -> str:
        from specivo_speech.realtime import audio

        t0 = time.monotonic()
        try:
            if decode_slots is None:
                await asyncio.to_thread(audio.decode, _KEEP_WARM_WAV, 5.0, self.max_seconds + 1.0)
            else:
                async with decode_slots:  # free, so this does not wait
                    await asyncio.to_thread(audio.decode, _KEEP_WARM_WAV, 5.0, self.max_seconds + 1.0)
        except Exception as exc:
            log.warning("keep-warm decode failed: %s", type(exc).__name__)
            return "failed"
        return f"{int((time.monotonic() - t0) * 1000)} ms"

    async def keep_warm(self, interval_secs: float, decode_slots: asyncio.Semaphore | None = None) -> None:
        """Background task: touch the model and the decoder after ``interval_secs`` idle.

        On a VM the hypervisor may reclaim guest memory the process has not touched for a
        while; the first request afterwards then pays to fault it back in (measured on
        the CPU server: inference 0.9 s normally, 3.7 s after 5 idle minutes, about 13 s
        after 45; decode 0.17 s normally, 2.2 s after 15). A round every idle minute
        keeps those pages in use. Runs until cancelled; a failed round is logged and the
        next one tried.
        """
        while not self.ready:
            await asyncio.sleep(1.0)
        log.info("Keep-warm on: a short decode and recognition after %gs without requests", interval_secs)
        while True:
            await asyncio.sleep(max(0.05, interval_secs - self.idle_secs))
            if self.idle_secs < interval_secs:
                continue  # a request ran meanwhile
            try:
                if not await self.keep_warm_once(decode_slots):
                    # a request holds the model; look again shortly
                    await asyncio.sleep(min(1.0, interval_secs))
            except Exception as exc:
                log.warning("keep-warm recognition failed: %s", type(exc).__name__)
                await asyncio.sleep(interval_secs)

    async def recognize(
        self,
        pcm: np.ndarray,
        word_timestamps: bool,
        deadline: float,
        request_id: str | None = None,
        language: str | None = None,
    ) -> tuple[Recognition, int, int]:
        """Run one recognition. Returns (result, wait_ms, inference_ms).

        Audio longer than ``window_secs`` is recognised window by window under one
        hold of the gate (see ``recognize_windows``).
        """
        loop = asyncio.get_running_loop()
        t_wait = loop.time()
        await self.gate.acquire(deadline)
        wait_ms = int((loop.time() - t_wait) * 1000)
        abandoned = threading.Event()
        task = asyncio.ensure_future(
            asyncio.to_thread(self.recognize_windows, pcm, word_timestamps, abandoned, language)
        )
        # The model stays taken until the thread really finishes, even if the caller
        # has already been answered with deadline_exceeded.
        task.add_done_callback(self._finished)
        t0 = loop.time()
        try:
            result = await asyncio.wait_for(asyncio.shield(task), max(0.0, deadline - t0))
        except TimeoutError as exc:
            # Windows not started yet are skipped; the one running finishes first.
            abandoned.set()
            finished: asyncio.Future[int] = loop.create_future()
            task.add_done_callback(lambda t: _abandoned_done(t, finished, int((loop.time() - t0) * 1000), request_id))
            raise DeadlineExceeded(wait_ms, int((loop.time() - t0) * 1000), finished) from exc
        return result, wait_ms, int((loop.time() - t0) * 1000)

    def recognize_windows(
        self,
        pcm: np.ndarray,
        word_timestamps: bool,
        abandoned: threading.Event | None = None,
        language: str | None = None,
    ) -> Recognition:
        """Recognise ``pcm`` in one model call, or window by window when it is longer
        than ``window_secs``; runs in a worker thread.

        Windows go to the model one after another, so memory and CPU use stay those of
        a single call of at most ``window_secs``. Once ``abandoned`` is set (the caller
        got ``deadline_exceeded``), the windows not yet started are skipped. Without
        ``language``, the language the first window was recognised in holds for the rest.
        """
        chunks = windowing.split(pcm, self.window_secs, self.search_secs)
        if len(chunks) <= 1:
            return self.recognizer.recognize(pcm, word_timestamps, language)
        parts: list[tuple[float, Recognition]] = []
        for offset, chunk in chunks:
            if abandoned is not None and abandoned.is_set():
                raise Abandoned()
            result = self.recognizer.recognize(chunk, word_timestamps, language)
            language = language or result.language
            parts.append((offset / windowing.SAMPLE_RATE, result))
        return join_recognitions(parts)

    def _finished(self, task: asyncio.Future) -> None:
        self._last_used = time.monotonic()
        self.gate.release()
        if not task.cancelled() and task.exception() is not None:
            # retrieved here so an abandoned (timed-out) task does not warn later
            log.debug("recognition failed: %s", type(task.exception()).__name__)
