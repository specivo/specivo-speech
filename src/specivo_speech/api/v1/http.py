"""What every answer of the API gets: a request id, the error body, no caching of ``/v1``.

- ``X-Request-Id``: the client's value when it is 1 to 128 of ``A-Z a-z 0-9 . _ : -``,
  else a new UUID v7. On every response, and in every error body.
- ``Cache-Control: no-store`` on every ``/v1`` response that does not set its own:
  jobs change, content and transcripts are private.
- Every error, also FastAPI's validation errors, an unknown path (404), a wrong method
  (405 with ``Allow``) and an unexpected exception (500), answers with ``ErrorBody``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo_speech.api.v1.errors import ApiError, ErrorCode, bad_request, field_errors, invalid_params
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


class RequestContext:
    """ASGI middleware: the request id, and ``Cache-Control: no-store`` under ``/v1``."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        given = _header(scope, b"x-request-id")
        rid = given if given and _VALID_ID.match(given) else str(new_id())
        scope.setdefault("state", {})["request_id"] = rid
        no_store = scope["path"].startswith("/v1/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                names = {name.lower() for name, _ in headers}
                if b"x-request-id" not in names:
                    headers.append((b"x-request-id", rid.encode()))
                if no_store and b"cache-control" not in names:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key == name:
            return value.decode("latin-1")
    return None


def error_response(error: ApiError, request_id: str) -> JSONResponse:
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


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    rid = request_id_of(request.scope)
    log.error("Unexpected error (request %s)", rid, exc_info=exc)
    error = ApiError(500, ErrorCode.INTERNAL_ERROR, "Unexpected server error.", retryable=True)
    return error_response(error, rid)


def install(app: FastAPI) -> None:
    """The request context middleware and the error handlers."""
    app.add_middleware(RequestContext)
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected)
