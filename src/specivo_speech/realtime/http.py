"""The realtime worker's answers: the ``/v1`` error body and the failure log line.

``/v1/recognize`` answers like every ``/v1`` route (``api.v1.http``: ``ErrorBody``,
``X-Request-Id``, ``Cache-Control: no-store``); this worker's handlers also remember the
error code for its failure log line.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo_speech.api.v1 import http as v1_http
from specivo_speech.api.v1.errors import ApiError, ErrorCode, field_errors, invalid_params

log = logging.getLogger("realtime")

RECOGNIZE_PATH = "/v1/recognize"
STATUS_PATH = "/v1/recognize/status"


def render(request: Request, error: ApiError) -> JSONResponse:
    """``error`` in the ``/v1`` body; remembers the code for the log line."""
    request.state.error_code = str(error.code)
    return v1_http.error_response(error, v1_http.request_id_of(request.scope))


async def _api_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return render(request, exc)


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    return render(request, invalid_params(field_errors(list(exc.errors()))))


async def _pool_timeout(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PoolTimeout)
    return render(request, v1_http.pool_exhausted(request))


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    log.error("request %s failed: %s", v1_http.request_id_of(request.scope), type(exc).__name__)
    return render(request, ApiError(500, ErrorCode.INTERNAL_ERROR, "Unexpected server error.", retryable=True))


def install(app: FastAPI) -> None:
    """The ``/v1`` handlers, then this worker's, which also remember the code for the log line."""
    v1_http.install(app)
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(PoolTimeout, _pool_timeout)
    app.add_exception_handler(Exception, _unexpected)
    app.add_middleware(RecognizeLog)


class RecognizeLog:
    """ASGI middleware: one WARNING line per refused or failed recognize request (who, what,
    how long: identifiers, the error code, the audio duration and timings, never text or
    audio)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        watched = scope["method"] == "POST" and v1_http.route_path(scope) == RECOGNIZE_PATH
        started = time.monotonic()
        status = 500

        async def send_wrapped(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapped)
        except Exception:
            if watched:
                state = scope.setdefault("state", {})
                state.setdefault("error_code", ErrorCode.INTERNAL_ERROR.value)
                _log_failure(state, 500, started)
            raise
        if watched and not 200 <= status < 300:
            _log_failure(scope.get("state", {}), status, started)


def _log_failure(state: Mapping[str, Any], status: int, started: float) -> None:
    principal = state.get("principal")
    audio_ms = state.get("audio_ms")
    timings = dict(state.get("timings") or {})
    timings["total"] = int((time.monotonic() - started) * 1000)
    log.warning(
        "request %s failed: status=%d code=%s key=%s audio_ms=%s %s",
        state.get("request_id", "-"),
        status,
        state.get("error_code", "-"),
        principal.key_prefix if principal else "-",
        audio_ms if audio_ms is not None else "-",
        " ".join(f"{k}={v}" for k, v in timings.items()),
    )
