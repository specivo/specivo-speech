"""Limits on upload requests, applied before their body is read (an ASGI middleware).

For a ``POST`` of a ``multipart/form-data`` body to an upload path (a JSON body of the
same path is small and read by the route with its own limit):

- **Too many at once:** at most ``MAX_CONCURRENT_UPLOADS`` upload requests are received
  at the same time per API process. One more is answered at once with 503 and
  ``Retry-After``, before its body is read. Waiting instead would hold the connection
  and spool the body anyway; a client retries later.
- **Too large, declared:** a ``Content-Length`` above ``MAX_UPLOAD_BYTES`` plus
  ``MULTIPART_OVERHEAD`` (the form's boundaries and other fields) is answered with 413
  before the body is read.
- **Too large, chunked (or a wrong length):** the body is counted as it arrives; past
  the same limit the request is cut off and answered with 413, so an oversized upload
  is not spooled to its end.

The route still checks the file's own size (``MAX_UPLOAD_BYTES``) as it stores it.
The answers are the API's error body (``ErrorBody``) with the request id.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.http import request_id_of

# Room for the multipart boundaries, part headers and the small form fields.
MULTIPART_OVERHEAD = 1024 * 1024
RETRY_AFTER_SECS = 5


class BodyTooLarge(Exception):
    """The request body passed the limit while it was read."""


class UploadLimits:
    def __init__(
        self, app: ASGIApp, *, paths: Collection[str], max_body: Callable[[], int], max_active: Callable[[], int]
    ) -> None:
        self.app = app
        self.paths = frozenset(paths)
        self._max_body = max_body
        self._max_active = max_active
        self.active = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_upload(scope, self.paths):
            await self.app(scope, receive, send)
            return
        if self.active >= self._max_active():
            busy = ApiError(
                503,
                ErrorCode.BUSY,
                "Too many uploads in progress; retry later.",
                retryable=True,
                headers={"Retry-After": str(RETRY_AFTER_SECS)},
            )
            await _reply(scope, send, busy)
            return
        limit = self._max_body() + MULTIPART_OVERHEAD
        declared = _header(scope, b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await _reply(scope, send, _too_large(limit))
            return
        self.active += 1
        try:
            await _limited(self.app, scope, receive, send, limit)
        finally:
            self.active -= 1


async def _limited(app: ASGIApp, scope: Scope, receive: Receive, send: Send, limit: int) -> None:
    received = 0
    over = False
    started = False

    async def counting_receive() -> Message:
        nonlocal received, over
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > limit:
                over = True
                raise BodyTooLarge
        return message

    async def guarded_send(message: Message) -> None:
        nonlocal started
        if over:
            return  # the app's answer to the broken body; ours goes out below
        started = started or message["type"] == "http.response.start"
        await send(message)

    try:
        await app(scope, counting_receive, guarded_send)
    except BodyTooLarge:
        pass
    except Exception:
        if not over:
            raise
    if over and not started:
        await _reply(scope, send, _too_large(limit))


def _is_upload(scope: Scope, paths: frozenset[str]) -> bool:
    if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in paths:
        return False
    content_type = _header(scope, b"content-type") or ""
    return content_type.split(";", 1)[0].strip().lower() == "multipart/form-data"


def _too_large(limit: int) -> ApiError:
    message = f"The body is larger than {limit} bytes."
    return ApiError(413, ErrorCode.TOO_LARGE, message, headers={"Connection": "close"})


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
