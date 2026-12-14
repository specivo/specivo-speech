"""One recognize request, from the checked key to the answer.

Ready check, routing, the body read into memory, the in-memory decode (at most
``_MAX_PARALLEL_DECODES`` at once, refused as ``busy`` beyond), the length check, the day's
quota (``realtime.quota``), the silence shortcut, the model behind its gate with the
deadline, the answer. Before the answer only the call's row in the quota is written, for a
tenant that has one; the usage record goes out after it, or for a 504 once the abandoned
recognition ends (``realtime.usage``).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import Request

from specivo_speech.api.v1.errors import ApiError, ErrorCode, retry_later
from specivo_speech.api.v1.routers import recognize as contract
from specivo_speech.core import metrics
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import RealtimeSettings
from specivo_speech.realtime import audio, quota, usage
from specivo_speech.realtime.body import bad_audio, read_audio
from specivo_speech.realtime.gate import Busy
from specivo_speech.realtime.pinned import PinnedModels
from specivo_speech.realtime.service import DeadlineExceeded, Recognition, RecognizeService
from specivo_speech.realtime.usage import RecognizeUsage
from specivo_speech.registry.catalogue import ModelEntry

log = logging.getLogger("realtime")

# Decoding runs before the model gate; this bounds how many ffmpeg processes run at once.
MAX_PARALLEL_DECODES = 2
# Request bodies read at once (each up to RECOGNIZE_MAX_BYTES in memory); beyond: busy.
MAX_PARALLEL_BODIES = 16
# Decode this much past the limit, so "too long" can be told from "exactly at the limit".
_DECODE_MARGIN_SECS = 1.0
# The language of a detecting model's answer when it never ran (silence).
UNDETERMINED = "und"

# ``speech_recognize_*{code}``: an answer, or an error that is no ``ApiError`` (a 500);
# ``{model}`` before routing chose one.
OK = "ok"
UNEXPECTED = "error"
NO_MODEL = "none"
# Documented codes answered by the key check, before ``run`` counts the call.
_BEFORE_FLOW = frozenset({ErrorCode.RATE_LIMITED})


class Slots(asyncio.Semaphore):
    """A semaphore that knows its size and how many of its slots are taken (the status)."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.limit = limit
        self.in_use = 0

    async def acquire(self) -> Literal[True]:
        await super().acquire()
        self.in_use += 1
        return True

    def release(self) -> None:
        self.in_use -= 1
        super().release()


@dataclass(frozen=True)
class Params:
    model: str | None = None
    language: str | None = None
    words: bool = False
    text: str = "both"


@dataclass(frozen=True)
class Answer:
    body: dict[str, Any]
    usage: RecognizeUsage


def _busy() -> ApiError:
    return retry_later(503, ErrorCode.BUSY, "The recogniser is busy; retry shortly.", 1)


@dataclass
class _Clock:
    """One request as it runs: its parameters, its start and deadline (``loop.time()``
    values) and its timings."""

    request: Request
    params: Params
    loop: asyncio.AbstractEventLoop
    start: float
    deadline: float
    deadline_secs: float
    timings: dict[str, int]
    # The call's row in the day's quota, until its usage record takes it over.
    held: uuid.UUID | None = None

    def ms_since(self, t: float) -> int:
        return int((self.loop.time() - t) * 1000)


async def run(request: Request, params: Params) -> Answer:
    """One recognize call, counted in ``speech_recognize_*`` by model and outcome."""
    started = time.monotonic()
    code = UNEXPECTED
    try:
        answer = await _run(request, params)
        code = OK
        return answer
    except ApiError as exc:
        code = request.state.error_code = str(exc.code)  # also for the failure log line
        raise
    finally:
        _observe(request, code, time.monotonic() - started)


def _observe(request: Request, code: str, seconds: float) -> None:
    model = metrics.label(getattr(request.state, "model_id", None)) or NO_MODEL
    metrics.RECOGNIZE_REQUESTS.labels(model, metrics.label(code)).inc()
    metrics.RECOGNIZE_SECONDS.labels(model, metrics.label(code)).observe(seconds)
    timings = getattr(request.state, "timings", None) or {}
    if "wait" in timings:
        metrics.RECOGNIZE_WAIT.labels(model).observe(timings["wait"] / 1000)


def prime_metrics(model_ids: list[str]) -> None:
    """``speech_recognize_requests_total`` of each pinned model with ``ok`` and every code
    the route documents (``api.v1.routers.recognize.ERRORS``), and of ``none`` (no model
    chosen yet) with the error codes; ``speech_recognize_seconds`` of each model's answers
    and ``speech_recognize_wait_seconds`` of each model; all at 0. A few pairs never occur
    (an error of routing with a model, of the audio without one) and stay at 0."""
    documented = (str(code) for codes in contract.ERRORS.values() for code in codes if code not in _BEFORE_FLOW)
    errors = [UNEXPECTED, *dict.fromkeys(documented)]
    metrics.prime(
        metrics.RECOGNIZE_REQUESTS,
        [(model, code) for model in model_ids for code in (OK, *errors)] + [(NO_MODEL, code) for code in errors],
    )
    metrics.prime(metrics.RECOGNIZE_SECONDS, [(model, OK) for model in model_ids])
    metrics.prime(metrics.RECOGNIZE_WAIT, [(model,) for model in model_ids])


async def _run(request: Request, params: Params) -> Answer:
    cfg: RealtimeSettings = request.app.state.settings
    loop = asyncio.get_running_loop()
    start = loop.time()
    clock = _Clock(request, params, loop, start, start + cfg.deadline_secs, cfg.deadline_secs, {})
    request.state.timings = clock.timings  # read by the failure log line
    try:
        return await _answer(clock, cfg)
    except BaseException:  # a cancelled call too: no usage record will replace its row
        if clock.held is not None:
            request.app.state.abandoned_rows.release(request.state.principal, clock.held)
        raise


async def _count(clock: _Clock, audio_ms: int) -> uuid.UUID | None:
    """The call's audio in the tenant's quota of the day; the id of its row (None: no quota)."""
    # Held before it is written: a call cancelled during the commit gives it back as well.
    call_id = clock.held = new_id()
    call = quota.Call(call_id, audio_ms, clock.deadline_secs, clock.deadline - clock.loop.time())
    try:
        counted = await quota.reserve(clock.request.state.principal, call, clock.request.app.state.settings)
    except ApiError:  # refused: nothing was written
        clock.held = None
        raise
    if not counted:
        clock.held = None
    return clock.held


async def _answer(clock: _Clock, cfg: RealtimeSettings) -> Answer:
    request, params, start = clock.request, clock.params, clock.start
    models: PinnedModels | None = request.app.state.models
    if models is None or not models.ready:
        raise retry_later(503, ErrorCode.NOT_READY, "The models are loading.", 5)
    service, entry, language = models.route(params.model, params.language)
    request.state.model_id = entry.id

    decoded = await _decode(request, cfg, clock)
    request.state.audio_ms = decoded.duration_ms
    if decoded.duration_ms > cfg.max_seconds * 1000:
        raise ApiError(413, ErrorCode.TOO_LARGE, f"The audio is longer than the limit of {cfg.max_seconds:g}s.")
    if decoded.duration_ms > service.window_secs * 1000:
        # several model calls (windows): the longer deadline, from the request start
        clock.deadline_secs = max(cfg.deadline_secs, cfg.long_deadline_secs)
        clock.deadline = start + clock.deadline_secs

    principal, device, request_id = request.state.principal, models.device, request.state.request_id
    audio_ms = decoded.duration_ms  # not ``decoded``: a 504's row must not keep the samples alive
    call_id = await _count(clock, audio_ms)

    def usage_of(compute_ms: int) -> RecognizeUsage:
        return RecognizeUsage(principal, entry.id, audio_ms, compute_ms, device, request_id, call_id)

    if decoded.rms_dbfs() < cfg.silence_dbfs:
        result, wait_ms, inference_ms = Recognition(text="", text_raw="", language=language), 0, 0
    else:
        result, wait_ms, inference_ms = await _infer(clock, service, decoded, language, usage_of)

    clock.timings["wait"] = wait_ms  # read by the metrics too
    timings = {**clock.timings, "wait": wait_ms, "inference": inference_ms, "total": clock.ms_since(start)}
    log.info(
        "request %s key=%s model=%s audio_ms=%d decode=%d wait=%d inference=%d total=%d",
        request.state.request_id,
        principal.key_prefix,
        entry.id,
        decoded.duration_ms,
        timings["decode"],
        wait_ms,
        inference_ms,
        timings["total"],
    )
    return Answer(_body(clock, entry, decoded, result, timings), usage_of(inference_ms))


async def _read_body(request: Request, cfg: RealtimeSettings, clock: _Clock) -> bytes:
    """The body, read within the request's deadline and only while fewer than
    ``MAX_PARALLEL_BODIES`` bodies are being read: memory stays bounded."""
    bodies: asyncio.Semaphore = request.app.state.body_slots
    if bodies.locked():
        raise _busy()
    async with bodies:
        try:
            async with asyncio.timeout(max(0.1, clock.deadline - clock.loop.time())):
                return await read_audio(request, cfg)
        except TimeoutError:
            raise ApiError(
                408,
                ErrorCode.REQUEST_TIMEOUT,
                "The body did not arrive within the deadline.",
                retryable=True,
                headers={"Connection": "close"},
            ) from None


async def _decode(request: Request, cfg: RealtimeSettings, clock: _Clock) -> audio.DecodedAudio:
    body = await _read_body(request, cfg, clock)
    t_decode = time.monotonic()
    slots: asyncio.Semaphore = request.app.state.decode_slots
    if slots.locked():
        raise _busy()
    try:
        async with slots:
            decoded = await asyncio.to_thread(
                audio.decode,
                body,
                max(0.5, min(5.0, clock.deadline - clock.loop.time())),
                cfg.max_seconds + _DECODE_MARGIN_SECS,
            )
    except audio.BadAudio as exc:
        raise bad_audio(str(exc)) from exc
    finally:
        del body
    clock.timings["decode"] = int((time.monotonic() - t_decode) * 1000)
    return decoded


async def _infer(
    clock: _Clock,
    service: RecognizeService,
    decoded: audio.DecodedAudio,
    language: str | None,
    usage_of: Callable[[int], RecognizeUsage],
) -> tuple[Recognition, int, int]:
    t_model = clock.loop.time()
    try:
        state = clock.request.state
        return await service.recognize(
            decoded.pcm,
            clock.params.words,
            clock.deadline,
            state.request_id,
            language=language,
            tenant=state.principal.tenant.tenant_id,
        )
    except Busy as exc:
        clock.timings["wait"] = clock.ms_since(t_model)
        raise _busy() from exc
    except DeadlineExceeded as exc:
        clock.timings["wait"], clock.timings["inference"] = exc.wait_ms, exc.inference_ms
        if exc.finished is not None:
            rows: usage.AbandonedRows = clock.request.app.state.abandoned_rows
            rows.record_when_done(exc.finished, usage_of)
            clock.held = None  # the record settles it
        raise ApiError(
            504, ErrorCode.DEADLINE_EXCEEDED, f"No result within {clock.deadline_secs:g}s.", retryable=True
        ) from exc


def _body(
    clock: _Clock, entry: ModelEntry, decoded: audio.DecodedAudio, result: Recognition, timings: dict[str, int]
) -> dict[str, Any]:
    params = clock.params
    body: dict[str, Any] = {
        "request_id": clock.request.state.request_id,
        "model": entry.id,
        "language": result.language or (entry.languages[0] if len(entry.languages) == 1 else UNDETERMINED),
        "audio": {
            "duration_ms": decoded.duration_ms,
            "sample_rate": decoded.sample_rate,
            "channels": decoded.channels,
            "resampled": decoded.resampled,
        },
        "no_speech": not (result.text or result.text_raw),
        "text": result.text if params.text in ("both", "punctuated") else None,
        "text_raw": result.text_raw if params.text in ("both", "raw") else None,
        "timings_ms": timings,
    }
    if params.words:
        body["words"] = _words(result, params.text) if entry.native_word_timings else None
    return body


def _words(result: Recognition, text_mode: str) -> list[dict[str, Any]]:
    source = result.words_raw if text_mode == "raw" else result.words
    return [
        {"w": w.text, "start_ms": int(round(w.start * 1000)), "end_ms": int(round(w.end * 1000)), "conf": None}
        for w in source
    ]
