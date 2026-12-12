"""Limits on request bodies, applied before they are read (ASGI middlewares).

``JsonBodyLimit``: every request but uploads and recognize audio has a body of at most
``limit`` bytes, declared or counted as it arrives; a larger one is cut off with 413. FastAPI
reads a JSON body whole before it runs the key check, so without this anybody could fill the
process's memory. ``UploadLimits`` is for the uploads:

For a ``POST`` of a ``multipart/form-data`` body to an upload path (matched on the
route path, so also under ``ROOT_PATH``; a JSON body of the same path is small and read
by the route with its own limit):

- **Too many at once:** at most ``MAX_CONCURRENT_UPLOADS`` upload requests are received
  at the same time per API process. One more is answered at once with 503 and
  ``Retry-After``, before its body is read. Waiting instead would hold the connection
  and spool the body anyway; a client retries later. (The routes add a per-tenant cap,
  ``MAX_CONCURRENT_UPLOADS_PER_TENANT``, once the key is known.)
- **Too large, declared:** a ``Content-Length`` above ``MAX_UPLOAD_BYTES`` plus
  ``MULTIPART_OVERHEAD`` (the form's boundaries and other fields) is answered with 413
  before the body is read.
- **Too large, chunked (or a wrong length):** the body is counted as it arrives; past
  the same limit the request is cut off and answered with 413, so an oversized upload
  is not spooled to its end.
- **Too slow:** after ``UPLOAD_RATE_GRACE_SECS`` the body must keep arriving at
  ``UPLOAD_MIN_BYTES_PER_SEC`` on average; a body that falls behind (also one that
  stalls) is cut off with 408 ``request_timeout`` and ``Connection: close``, so a slow
  client cannot hold an upload slot. A reverse proxy in front should have body and read
  timeouts of its own (for example nginx ``client_body_timeout``).

The route still checks the file's own size (``MAX_UPLOAD_BYTES``) as it stores it.
The answers are the API's error body (``ErrorBody``) with the request id.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Protocol

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.http import request_id_of, route_path

# Room for the multipart boundaries, part headers and the small form fields.
MULTIPART_OVERHEAD = 1024 * 1024
RETRY_AFTER_SECS = 5


class BodyRefused(Exception):
    """The request body broke a limit while it was read."""

    def __init__(self, error: ApiError) -> None:
        super().__init__(error.code)
        self.error = error


@dataclass(frozen=True)
class _Pace:
    """The minimum average rate after a grace period (``min_rate`` 0: no check)."""

    min_rate: int
    grace_secs: float
    started: float

    def deadline(self, received: int) -> float | None:
        """When the body must have gone on (monotonic), for ``received`` bytes so far."""
        if self.min_rate <= 0:
            return None
        return self.started + self.grace_secs + received / self.min_rate


class Limits(Protocol):
    """The settings the middleware reads (``core.settings.Settings`` has them)."""

    max_upload_bytes: int
    max_concurrent_uploads: int
    upload_min_bytes_per_sec: int
    upload_rate_grace_secs: float


class UploadLimits:
    def __init__(self, app: ASGIApp, *, paths: Collection[str], limits: Callable[[], Limits]) -> None:
        self.app = app
        self.paths = frozenset(paths)
        self._limits = limits  # read per request: a test may change the settings
        self.active = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_upload(scope, self.paths):
            await self.app(scope, receive, send)
            return
        limits = self._limits()
        if self.active >= limits.max_concurrent_uploads:
            await _reply(scope, send, busy())
            return
        limit = limits.max_upload_bytes + MULTIPART_OVERHEAD
        declared = _header(scope, b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await _reply(scope, send, _too_large(limit))
            return
        pace = _Pace(limits.upload_min_bytes_per_sec, limits.upload_rate_grace_secs, time.monotonic())
        self.active += 1
        try:
            await _limited(self.app, scope, _Guarded(receive, limit, pace), send)
        finally:
            self.active -= 1


def busy() -> ApiError:
    return ApiError(
        503,
        ErrorCode.BUSY,
        "Too many uploads in progress; retry later.",
        retryable=True,
        headers={"Retry-After": str(RETRY_AFTER_SECS)},
    )


class JsonBodyLimit:
    """``limit`` bytes for the body of every path not in ``exempt`` (they have their own limits)."""

    def __init__(self, app: ASGIApp, *, limit: int, exempt: Collection[str]) -> None:
        self.app = app
        self.limit = limit
        self.exempt = frozenset(exempt)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or route_path(scope) in self.exempt:
            await self.app(scope, receive, send)
            return
        declared = _header(scope, b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.limit:
            await _reply(scope, send, _too_large(self.limit))
            return
        await _limited(self.app, scope, _Guarded(receive, self.limit, _Pace(0, 0, 0)), send)


class _Guarded:
    """``receive`` that counts the body and keeps its pace; raises ``BodyRefused``."""

    def __init__(self, receive: Receive, limit: int, pace: _Pace) -> None:
        self._receive = receive
        self._limit = limit
        self._pace = pace
        self.received = 0
        self.refused: ApiError | None = None

    async def __call__(self) -> Message:
        deadline = self._pace.deadline(self.received)
        try:
            if deadline is None:
                message = await self._receive()
            else:
                message = await asyncio.wait_for(self._receive(), max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            self._refuse(_too_slow())
        if message["type"] == "http.request":
            self.received += len(message.get("body", b""))
            if self.received > self._limit:
                self._refuse(_too_large(self._limit))
        return message

    def _refuse(self, error: ApiError) -> None:
        self.refused = error
        raise BodyRefused(error)


async def _limited(app: ASGIApp, scope: Scope, receive: _Guarded, send: Send) -> None:
    started = False

    async def guarded_send(message: Message) -> None:
        nonlocal started
        if receive.refused is not None:
            return  # the app's answer to the broken body; ours goes out below
        started = started or message["type"] == "http.response.start"
        await send(message)

    try:
        await app(scope, receive, guarded_send)
    except BodyRefused:
        pass
    except Exception:
        if receive.refused is None:
            raise
    if receive.refused is not None and not started:
        await _reply(scope, send, receive.refused)


def _is_upload(scope: Scope, paths: frozenset[str]) -> bool:
    if scope["type"] != "http" or scope["method"] != "POST" or route_path(scope) not in paths:
        return False
    content_type = _header(scope, b"content-type") or ""
    return content_type.split(";", 1)[0].strip().lower() == "multipart/form-data"


def _too_large(limit: int) -> ApiError:
    message = f"The body is larger than {limit} bytes."
    return ApiError(413, ErrorCode.TOO_LARGE, message, headers={"Connection": "close"})


def _too_slow() -> ApiError:
    message = "The upload arrived too slowly; retry."
    return ApiError(408, ErrorCode.REQUEST_TIMEOUT, message, retryable=True, headers={"Connection": "close"})


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key == name:
            return value.decode("latin-1")
    return None


async def _reply(scope: Scope, send: Send, error: ApiError) -> None:
    rid = request_id_of(scope)
    body = json.dumps(error.body(rid).model_dump(mode="json")).encode()
    raw = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    raw += [(k.lower().encode(), v.encode()) for k, v in error.headers.items()]
    await send({"type": "http.response.start", "status": error.status, "headers": raw})
    await send({"type": "http.response.body", "body": body})
