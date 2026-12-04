"""Realtime recognize worker: ``POST /api/v1/recognize`` with one pinned model.

A separate process from the API and the batch daemon (run with ``specivo-speech realtime``),
so a short request never waits behind a batch file or a model swap.

Stateless by design: the request body is read into memory with a size cap, decoded
through ffmpeg pipes, recognised, and dropped. No audio and no text is written to disk,
to the database or to the logs. Multipart bodies are parsed in memory too, because the
framework's own form parser spools uploads over 1 MB to a temporary file.

The response object is shaped so that a later streaming mode (``/api/v1/recognize/stream``)
can send the same object as its ``partial`` and ``final`` messages.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from email.parser import BytesParser
from email.policy import HTTP
from typing import TYPE_CHECKING, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from specivo_speech.api.auth import KEY_CHECKS, Restriction, authenticate, check_restrictions
from specivo_speech.core.settings import RealtimeSettings, get_realtime_settings, get_settings
from specivo_speech.realtime import audio
from specivo_speech.realtime.service import (
    Busy,
    DeadlineExceeded,
    Recognition,
    RecognizeService,
    known_model,
    model_entry,
    recognizer_for,
    resolve_language,
)
from specivo_speech.store import engine as store_engine

if TYPE_CHECKING:
    from specivo_speech.registry.catalogue import ModelEntry

log = logging.getLogger("realtime")

AUDIO_TYPES = {
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/vnd.wave",
    "audio/mpeg",
    "audio/mp3",
    "audio/ogg",
    "audio/opus",
    "audio/flac",
    "audio/x-flac",
}
_MULTIPART_OVERHEAD = 64 * 1024
# Decoding runs before the model gate; this bounds how many ffmpeg processes run at once.
_MAX_PARALLEL_DECODES = 2
# Decode this much past the limit, so "too long" can be told from "exactly at the limit".
_DECODE_MARGIN_SECS = 1.0
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")


class RecognizeError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


def _error_response(
    request: Request, status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None) or str(uuid.uuid4())
    request.state.error_code = code  # for the failure log line (request_id middleware)
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message}, "request_id": request_id},
        headers={**(headers or {}), "X-Request-Id": request_id},
    )


RECOGNIZE_PATH = "/api/v1/recognize"
HEALTH_PATH = "/api/v1/recognize/health"
STATUS_PATH = "/api/v1/recognize/status"


def _log_failure(request: Request, status: int, started: float) -> None:
    """One WARNING line per refused or failed recognize request: who, what, how long.

    Only identifiers, the error code, the audio duration and timings: never text or audio.
    """
    state = request.state
    principal = getattr(state, "principal", None)
    audio_ms = getattr(state, "audio_ms", None)
    timings = dict(getattr(state, "timings", None) or {})
    timings["total"] = int((time.monotonic() - started) * 1000)
    log.warning(
        "request %s failed: status=%d code=%s key=%s audio_ms=%s %s",
        getattr(state, "request_id", "-"),
        status,
        getattr(state, "error_code", "-"),
        principal.key_prefix if principal else "-",
        audio_ms if audio_ms is not None else "-",
        " ".join(f"{k}={v}" for k, v in timings.items()),
    )


def _pinned_entry(model_id: str, pinned: list[str]) -> ModelEntry:
    """The entry of a model this worker pins: 409 for a known model it does not pin,
    422 for an unknown one or one not allowed on the synchronous path."""
    if model_id not in pinned and known_model(model_id):
        raise RecognizeError(
            409, "model_not_loaded", f"model '{model_id}' is not pinned on this worker; pinned: {', '.join(pinned)}"
        )
    try:
        return model_entry(model_id)
    except ValueError as exc:
        raise RecognizeError(422, "invalid_params", str(exc)) from exc


def create_app(
    service: RecognizeService | None = None,
    settings: RealtimeSettings | None = None,
) -> FastAPI:
    """Build the app. Tests pass a ready service with a fake recogniser."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        keepwarm = None
        owns_engine = False
        if app.state.service is None:
            api_settings = get_settings()
            api_settings.require_database_password()
            from specivo_speech.store.migrate import prepare_schema

            await asyncio.to_thread(prepare_schema, api_settings.migrate_on_start)
            # Key lookups only: a small pool (the API's default is sized for uploads).
            store_engine.configure(async_=store_engine.make_async_engine(pool_size=2, max_overflow=4, pool_timeout=10))
            owns_engine = True
            cfg = app.state.settings
            app.state.service = RecognizeService(
                recognizer_for(cfg.model, cfg.device), cfg.max_waiting, cfg.wait_secs, cfg.max_seconds, cfg.window_secs
            )
            # Load in the background: health answers 503 not_ready until the warm-up ran.
            app.state.loader = asyncio.create_task(asyncio.to_thread(app.state.service.load_and_warm_up))
        interval = app.state.settings.keepwarm_secs
        if interval > 0:
            # waits for the service to be ready, then keeps the model's memory in use
            keepwarm = asyncio.create_task(app.state.service.keep_warm(interval, app.state.decode_slots))
        yield
        if keepwarm is not None:
            keepwarm.cancel()
            try:
                await keepwarm
            except asyncio.CancelledError:
                pass
        if owns_engine:
            await store_engine.dispose_async()

    app = FastAPI(
        title="Remote Transcribe API: realtime recognize",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.service = service
    app.state.settings = settings or get_realtime_settings()
    app.state.decode_slots = asyncio.Semaphore(_MAX_PARALLEL_DECODES)

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        given = request.headers.get("x-request-id", "")
        request.state.request_id = given if _REQUEST_ID_RE.match(given) else str(uuid.uuid4())
        watched = request.method == "POST" and request.url.path == RECOGNIZE_PATH
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            if watched:
                request.state.error_code = "internal"
                _log_failure(request, 500, started)
            raise
        if watched and not 200 <= response.status_code < 300:
            _log_failure(request, response.status_code, started)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    @app.exception_handler(RecognizeError)
    async def _recognize_error(request: Request, exc: RecognizeError):
        return _error_response(request, exc.status, exc.code, exc.message, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        fields = ", ".join(".".join(str(p) for p in e["loc"][1:]) for e in exc.errors())
        return _error_response(request, 422, "invalid_params", f"invalid parameter: {fields}")

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        log.error("request %s failed: %s", getattr(request.state, "request_id", "-"), type(exc).__name__)
        return _error_response(request, 500, "internal", "internal error")

    app.add_api_route(HEALTH_PATH, _health, methods=["GET"])
    app.add_api_route(STATUS_PATH, _status, methods=["GET"], dependencies=[Depends(require_recognize)])

    @app.post(RECOGNIZE_PATH, dependencies=[Depends(require_recognize)])
    async def recognize(
        request: Request,
        model: str | None = Query(default=None),
        language: str | None = Query(default=None),
        words: bool = Query(default=False),
        text: Literal["both", "punctuated", "raw"] = Query(default="both"),
    ):
        cfg: RealtimeSettings = request.app.state.settings
        loop = asyncio.get_running_loop()
        t_start = loop.time()
        deadline = t_start + cfg.deadline_secs
        timings: dict[str, int] = {}
        request.state.timings = timings  # read by the failure log line

        svc: RecognizeService | None = request.app.state.service
        if svc is None or not svc.ready:
            raise RecognizeError(503, "not_ready", "model is loading", {"Retry-After": "5"})

        spec = _pinned_entry(model or svc.model_ids[0], svc.model_ids)
        try:
            lang = resolve_language(spec, language)
        except ValueError as exc:
            raise RecognizeError(422, "invalid_params", str(exc)) from exc

        body = await _read_audio(request, cfg)

        t_decode = time.monotonic()
        slots: asyncio.Semaphore = request.app.state.decode_slots
        if slots.locked():
            raise RecognizeError(503, "busy", "the recogniser is busy; retry shortly", {"Retry-After": "1"})
        try:
            async with slots:
                decoded = await asyncio.to_thread(
                    audio.decode,
                    body,
                    max(0.5, min(5.0, deadline - loop.time())),
                    cfg.max_seconds + _DECODE_MARGIN_SECS,
                )
        except audio.BadAudio as exc:
            raise RecognizeError(400, "bad_audio", str(exc)) from exc
        finally:
            del body
        decode_ms = int((time.monotonic() - t_decode) * 1000)
        timings["decode"] = decode_ms
        request.state.audio_ms = decoded.duration_ms

        if decoded.duration_ms > cfg.max_seconds * 1000:
            raise RecognizeError(413, "too_large", f"audio is longer than the limit of {cfg.max_seconds:g}s")
        deadline_secs = cfg.deadline_secs
        if decoded.duration_ms > svc.window_secs * 1000:
            # several model calls (windows): the longer deadline, from the request start
            deadline_secs = max(cfg.deadline_secs, cfg.long_deadline_secs)
            deadline = t_start + deadline_secs

        wait_ms = inference_ms = 0
        if decoded.rms_dbfs() < cfg.silence_dbfs:
            result = Recognition(text="", text_raw="")
        else:
            t_model = loop.time()
            try:
                result, wait_ms, inference_ms = await svc.recognize(
                    decoded.pcm, words, deadline, request.state.request_id
                )
            except Busy as exc:
                timings["wait"] = int((loop.time() - t_model) * 1000)
                raise RecognizeError(
                    503, "busy", "the recogniser is busy; retry shortly", {"Retry-After": "1"}
                ) from exc
            except DeadlineExceeded as exc:
                timings["wait"], timings["inference"] = exc.wait_ms, exc.inference_ms
                raise RecognizeError(504, "deadline_exceeded", f"no result within {deadline_secs:g}s") from exc

        total_ms = int((loop.time() - t_start) * 1000)
        log.info(
            "request %s key=%s audio_ms=%d decode=%d wait=%d inference=%d total=%d",
            request.state.request_id,
            request.state.principal.key_prefix,
            decoded.duration_ms,
            decode_ms,
            wait_ms,
            inference_ms,
            total_ms,
        )
        return _response(
            request,
            spec.id,
            lang,
            decoded,
            result,
            words,
            text,
            {"decode": decode_ms, "wait": wait_ms, "inference": inference_ms, "total": total_ms},
        )

    return app


async def _health(request: Request):
    """No key: ``{"status": "ok"}`` once the model is warm, 503 ``not_ready`` before.

    Says nothing else (no models, queue or load error); the details are at
    ``GET /api/v1/recognize/status`` with a ``recognize`` (or ``admin``) key.
    """
    svc: RecognizeService | None = request.app.state.service
    if svc is None or not svc.ready:
        return _error_response(request, 503, "not_ready", "model is loading")
    return {"status": "ok"}


async def _status(request: Request):
    """Models, waiting requests, idle time and load error; needs the ``recognize`` scope."""
    svc: RecognizeService | None = request.app.state.service
    if svc is None:
        return {"status": "not_ready", "models": [], "waiting": 0, "idle_secs": 0, "load_error": None}
    return {
        "status": "ready" if svc.ready else "not_ready",
        "models": svc.model_ids,
        "waiting": svc.gate.waiting,
        "idle_secs": int(svc.idle_secs),
        "load_error": svc.load_error,
    }


async def require_recognize(request: Request) -> None:
    """Route dependency: a stored key with the ``recognize`` scope, in this worker's error format.

    The key check opens its own short transaction, so no connection is held while the
    request waits for the model or runs inference.
    """
    await _authorize(request)


KEY_CHECKS.add(require_recognize)


async def _authorize(request: Request) -> None:
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else None
    principal = await authenticate(token)
    if principal is None:
        raise RecognizeError(401, "unauthorized", "invalid or missing API key", {"WWW-Authenticate": "Bearer"})
    restriction = check_restrictions(principal, request.client.host if request.client else None, request.headers)
    if restriction is Restriction.ADDRESS:
        raise RecognizeError(403, "address_not_allowed", "this key cannot be used from this address")
    if restriction is Restriction.RATE_LIMITS:
        raise RecognizeError(403, "forbidden", "this key has rate limits, which this release cannot enforce")
    if not principal.allows("recognize"):
        raise RecognizeError(403, "forbidden", "API key lacks scope 'recognize'")
    request.state.principal = principal


async def _read_body_capped(request: Request, limit: int) -> bytes:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit:
        raise RecognizeError(413, "too_large", f"body exceeds {limit} bytes")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise RecognizeError(413, "too_large", f"body exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_audio(request: Request, cfg: RealtimeSettings) -> bytes:
    content_type = request.headers.get("content-type", "")
    media = content_type.split(";", 1)[0].strip().lower()
    if media == "multipart/form-data":
        raw = await _read_body_capped(request, cfg.max_bytes + _MULTIPART_OVERHEAD)
        data = _multipart_file(content_type, raw)
    elif media in AUDIO_TYPES:
        data = await _read_body_capped(request, cfg.max_bytes)
    else:
        raise RecognizeError(
            415,
            "unsupported_media_type",
            f"Content-Type must be one of {', '.join(sorted(AUDIO_TYPES))} "
            f"or multipart/form-data, got '{media or 'none'}'",
        )
    if len(data) > cfg.max_bytes:
        raise RecognizeError(413, "too_large", f"audio exceeds {cfg.max_bytes} bytes")
    if not data:
        raise RecognizeError(400, "bad_audio", "empty body")
    return data


def _multipart_file(content_type: str, body: bytes) -> bytes:
    """Return the ``file`` field of a multipart body, parsed in memory."""
    message = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body
    )
    if not message.is_multipart():
        raise RecognizeError(400, "bad_audio", "malformed multipart body")
    for part in message.iter_parts():
        if part.get_param("name", header="content-disposition") == "file":
            return part.get_payload(decode=True) or b""
    raise RecognizeError(400, "bad_audio", "multipart body has no 'file' field")


def _response(
    request: Request,
    model_id: str,
    language: str,
    decoded: audio.DecodedAudio,
    result: Recognition,
    want_words: bool,
    text_mode: str,
    timings: dict,
) -> dict:
    no_speech = not (result.text or result.text_raw)
    body = {
        "request_id": request.state.request_id,
        "model": model_id,
        "language": language,
        "audio": {
            "duration_ms": decoded.duration_ms,
            "sample_rate": decoded.sample_rate,
            "channels": decoded.channels,
            "resampled": decoded.resampled,
        },
        "no_speech": no_speech,
        "text": result.text if text_mode in ("both", "punctuated") else None,
        "text_raw": result.text_raw if text_mode in ("both", "raw") else None,
        "timings_ms": timings,
    }
    if want_words:
        source = result.words_raw if text_mode == "raw" else result.words
        body["words"] = [
            {"w": w.text, "start_ms": int(round(w.start * 1000)), "end_ms": int(round(w.end * 1000)), "conf": None}
            for w in source
        ]
    return body


app = create_app()
