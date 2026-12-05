"""The realtime worker's answers: the ``/v1`` error body, the deprecated routes' old one,
the failure log line, and the deprecation headers.

``/v1/recognize`` answers like every ``/v1`` route (``api.v1.http``: ``ErrorBody``,
``X-Request-Id``, ``Cache-Control: no-store``). The routes of 0.1.0 under
``/api/v1/recognize`` (deprecated in 0.2.0) keep their 0.1.0 answers, so a client written
for them sees no change: the body ``{"error": {"code", "message"}, "request_id"}`` and the
0.1.0 codes (``forbidden`` for a missing scope, ``internal``, ``invalid_params`` for a
model or language the worker cannot serve); every answer adds ``Deprecation`` and a
``Link`` to its successor. The limits added in 0.3.0 reach them too: 429 ``rate_limited``
and ``quota_exceeded`` in the same old body.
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
LEGACY_PATH = "/api/v1/recognize"
LEGACY_HEALTH_PATH = "/api/v1/recognize/health"
LEGACY_STATUS_PATH = "/api/v1/recognize/status"

# The day the 0.1.0 routes were deprecated (RFC 9745: a structured-field date, seconds since
# the epoch): 2026-12-04, the 0.2.0 development cycle.
DEPRECATED_SINCE = "@1796342400"
_SUCCESSORS = {LEGACY_PATH: "/v1/recognize", LEGACY_HEALTH_PATH: "/readyz"}

# /v1 codes the 0.1.0 routes answered differently.
_LEGACY_CODES: Mapping[str, str] = {
    ErrorCode.INSUFFICIENT_SCOPE: "forbidden",
    ErrorCode.INTERNAL_ERROR: "internal",
    ErrorCode.MODEL_UNAVAILABLE: "invalid_params",
    ErrorCode.UNSUPPORTED_LANGUAGE: "invalid_params",
}


def is_legacy(path: str) -> bool:
    return path == LEGACY_PATH or path.startswith(LEGACY_PATH + "/")


def _legacy_scope(request: Request) -> bool:
    return is_legacy(v1_http.route_path(request.scope))


def render(request: Request, error: ApiError) -> JSONResponse:
    """``error`` in the body of the route that failed; remembers the code for the log line."""
    rid = v1_http.request_id_of(request.scope)
    if not _legacy_scope(request):
        request.state.error_code = str(error.code)
        return v1_http.error_response(error, rid)
    code = _LEGACY_CODES.get(error.code, str(error.code))
    request.state.error_code = code
    body = {"error": {"code": code, "message": error.message}, "request_id": rid}
    return JSONResponse(body, status_code=error.status, headers={**error.headers, "X-Request-Id": rid})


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
    """The ``/v1`` handlers, then this worker's: both error bodies, by the route's path."""
    v1_http.install(app)
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(PoolTimeout, _pool_timeout)
    app.add_exception_handler(Exception, _unexpected)
    app.add_middleware(RecognizeLog)


class RecognizeLog:
    """ASGI middleware: one WARNING line per refused or failed recognize request (who, what,
    how long: identifiers, the error code, the audio duration and timings, never text or
    audio), and the deprecation headers of the 0.1.0 routes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = v1_http.route_path(scope)
        legacy = is_legacy(path)
        watched = scope["method"] == "POST" and path in (RECOGNIZE_PATH, LEGACY_PATH)
        started = time.monotonic()
        status = 500

        async def send_wrapped(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                if legacy:
                    message = {**message, "headers": [*message.get("headers", []), *_deprecation(scope, path)]}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapped)
        except Exception:
            if watched:
                state = scope.setdefault("state", {})
                state.setdefault("error_code", "internal" if legacy else ErrorCode.INTERNAL_ERROR.value)
                _log_failure(state, 500, started)
            raise
        if watched and not 200 <= status < 300:
            _log_failure(scope.get("state", {}), status, started)


def _deprecation(scope: Scope, path: str) -> list[tuple[bytes, bytes]]:
    headers = [(b"deprecation", DEPRECATED_SINCE.encode())]
    successor = _SUCCESSORS.get(path)
    if successor:
        link = f'<{scope.get("root_path", "")}{successor}>; rel="successor-version"'
        headers.append((b"link", link.encode("latin-1")))
    return headers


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
