"""What every answer of the API gets: a request id, the error body, safe headers.

``RequestContext`` wraps the whole application, outside Starlette's error middleware, so
an unexpected 500 gets the same headers as every other answer:

- ``X-Request-Id``: the client's value when it is 1 to 128 of ``A-Z a-z 0-9 . _ : -``,
  else a new UUID v7. On every response, and in every error body.
- ``Cache-Control: no-store`` on every ``/v1`` response that does not set its own:
  jobs change, content and transcripts are private.
- ``X-Content-Type-Options: nosniff`` and ``X-Robots-Tag: noindex, nofollow`` on every
  response.
- ``RateLimit-Policy`` and ``RateLimit`` on every answer to a key with a rate limit
  (the key check leaves them in the request's state, ``api.v1.security``).
- Its metrics, its span and its log context (``api.v1.observe``); every error answer
  counts in ``speech_http_errors_total`` by status, code and quota.

Paths are matched on the route path (``route_path``): without ``ROOT_PATH``'s prefix, so
a deployment under a path prefix gets the same headers and limits.
- Every error, also FastAPI's validation errors, an unknown path (404), a wrong method
  (405 with ``Allow``) and an unexpected exception (500), answers with ``ErrorBody``.
- No free database connection within the pool's wait (``pool_timeout``) answers 503
  ``busy`` with ``Retry-After``, not 500: the request was fine, the service is saturated.
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.telemetry import TelemetryConfig
from sqlalchemy.exc import DataError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo_speech.api.v1.errors import ApiError, ErrorCode, bad_request, field_errors, invalid_params, retry_later
from specivo_speech.api.v1.observe import header, observed
from specivo_speech.core import logs, metrics
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.ids import new_id

log = logging.getLogger("api")

REQUEST_ID_HEADER = "X-Request-Id"
_VALID_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

# Statuses Starlette raises itself, by the code they answer with.
_HTTP_CODES: dict[int, ErrorCode] = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    413: ErrorCode.TOO_LARGE,
    415: ErrorCode.UNSUPPORTED_MEDIA_TYPE,
    422: ErrorCode.INVALID_PARAMS,
}


def request_id_of(scope: Scope) -> str:
    return scope.get("state", {}).get("request_id") or ""


def route_path(scope: Scope) -> str:
    """The path the routes match: ``scope["path"]`` without the ``root_path`` prefix."""
    path: str = scope["path"]
    root: str = scope.get("root_path", "")
    if root and path.startswith(root):
        return path[len(root) :] or "/"
    return path


_ALWAYS = ((b"x-content-type-options", b"nosniff"), (b"x-robots-tag", b"noindex, nofollow"))


class RequestContext:
    """ASGI middleware: the request id and the headers every answer carries."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        given = header(scope, b"x-request-id")
        rid = given if given and _VALID_ID.match(given) else str(new_id())
        scope.setdefault("state", {})["request_id"] = rid
        no_store = route_path(scope).startswith("/v1/")
        with observed(scope, rid) as exchange:

            async def send_with_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    exchange.status = int(message["status"])
                    message = _with_headers(message, scope, rid, no_store)
                await send(message)

            await self.app(scope, receive, send_with_headers)


def _with_headers(message: Message, scope: Scope, rid: str, no_store: bool) -> Message:
    """The response start with the headers every answer carries."""
    headers = list(message.get("headers", []))
    names = {name.lower() for name, _ in headers}
    if b"x-request-id" not in names:
        headers.append((b"x-request-id", rid.encode()))
    if no_store and b"cache-control" not in names:
        headers.append((b"cache-control", b"no-store"))
    headers += [(name, value) for name, value in _ALWAYS if name not in names]
    headers += _rate_limit_headers(scope, names)
    return {**message, "headers": headers}


def _rate_limit_headers(scope: Scope, present: set[bytes]) -> list[tuple[bytes, bytes]]:
    """``RateLimit-Policy`` and ``RateLimit`` of a rate-limited key (``api.v1.security``)."""
    found: dict[str, str] = scope.get("state", {}).get("rate_limit_headers") or {}
    return [(k.lower().encode(), v.encode()) for k, v in found.items() if k.lower().encode() not in present]


def error_response(error: ApiError, request_id: str) -> JSONResponse:
    quota = (error.details or {}).get("quota")
    metrics.HTTP_ERRORS.labels(str(error.status), metrics.label(error.code), metrics.label(quota)).inc()
    headers = {**error.headers, REQUEST_ID_HEADER: request_id}
    body = error.body(request_id).model_dump(mode="json", exclude_none=False)
    return JSONResponse(body, status_code=error.status, headers=headers)


async def _api_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return error_response(exc, request_id_of(request.scope))


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors: list[Any] = list(exc.errors())
    if any(e.get("type") == "json_invalid" and tuple(e.get("loc", ()))[:1] == ("body",) for e in errors):
        return error_response(bad_request("The body is not valid JSON."), request_id_of(request.scope))
    return error_response(invalid_params(field_errors(errors)), request_id_of(request.scope))


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    fallback = ErrorCode.INTERNAL_ERROR if exc.status_code >= 500 else ErrorCode.BAD_REQUEST
    code = _HTTP_CODES.get(exc.status_code, fallback)
    messages = {
        ErrorCode.NOT_FOUND: "No such route.",
        ErrorCode.METHOD_NOT_ALLOWED: "The route does not take this method.",
    }
    headers = dict(exc.headers or {})
    error = ApiError(exc.status_code, code, messages.get(code, "The request cannot be served."), headers=headers)
    return error_response(error, request_id_of(request.scope))


async def _data_error(request: Request, exc: Exception) -> JSONResponse:
    """A value the validation let through but the database refuses: the same request
    fails again, so 400 and not retryable. Logged without the statement's parameters
    (the engines hide them)."""
    rid = request_id_of(request.scope)
    orig = getattr(exc, "orig", None)
    log.warning("Value refused by the database (request %s): %s", rid, type(orig or exc).__name__)
    message = "The request holds a value that cannot be stored."
    return error_response(ApiError(400, ErrorCode.BAD_REQUEST, message, retryable=False), rid)


def pool_exhausted(request: Request) -> ApiError:
    """The answer when no database connection was free within the pool's wait. Logged
    once per request (the request id only), so a saturated pool shows in the logs."""
    log.warning("No free database connection (request %s)", request_id_of(request.scope))
    return retry_later(503, ErrorCode.BUSY, "The service is busy; retry shortly.")


async def _pool_timeout(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PoolTimeout)
    return error_response(pool_exhausted(request), request_id_of(request.scope))


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    rid = request_id_of(request.scope)
    log.error("Unexpected error (request %s)", rid, exc_info=exc)
    error = ApiError(500, ErrorCode.INTERNAL_ERROR, "Unexpected server error.", retryable=True)
    return error_response(error, rid)


def _lifespan_send(send: Send) -> Send:
    """``send`` of the lifespan protocol: Starlette puts the whole traceback, messages included,
    into ``lifespan.startup.failed`` and ``lifespan.shutdown.failed``, and uvicorn logs it as a
    line's text. It is sent while the exception is handled, so it is still at hand here."""

    async def clean(message: Message) -> None:
        if message["type"] in ("lifespan.startup.failed", "lifespan.shutdown.failed"):
            error = sys.exception()
            why = f"{safe_error(error)}\n{logs.stack_without_messages(error)}" if error else "the reason is not known"
            message = {**message, "message": why}
        await send(message)

    return clean


_NO_FASTAPI_TELEMETRY: TelemetryConfig = {
    "tracing": False,
    "metrics": False,
    "logs": False,
    "auto_configure": False,  # also with FASTAPI_OTEL_AUTO_CONFIGURE=true
}


class SpeechAPI(FastAPI):
    """FastAPI with ``RequestContext`` outside the whole middleware stack (also outside
    the error middleware that answers an unexpected exception), and without FastAPI's own
    OpenTelemetry signals: its spans carry the path and the query string. Ours are in
    ``api.v1.observe``. A failed start or stop reports its traceback without messages."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options, telemetry=_NO_FASTAPI_TELEMETRY)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await super().__call__(scope, receive, _lifespan_send(send) if scope["type"] == "lifespan" else send)

    def build_middleware_stack(self) -> ASGIApp:
        return RequestContext(super().build_middleware_stack())


def install(app: FastAPI) -> None:
    """The error handlers (``RequestContext`` comes with ``SpeechAPI``)."""
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(DataError, _data_error)
    app.add_exception_handler(PoolTimeout, _pool_timeout)
    app.add_exception_handler(Exception, _unexpected)
