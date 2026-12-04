"""Limits on upload requests, applied before their body is read (an ASGI middleware).

For a ``POST`` to an upload path:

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
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection

from starlette.types import ASGIApp, Message, Receive, Scope, Send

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
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return
        if self.active >= self._max_active():
            await _reply(send, 503, "Too many uploads in progress; retry later", {"retry-after": str(RETRY_AFTER_SECS)})
            return
        limit = self._max_body() + MULTIPART_OVERHEAD
        declared = _content_length(scope)
        if declared is not None and declared > limit:
            await _reply(send, 413, f"Request body exceeds {limit} bytes", {"connection": "close"})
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
        await _reply(send, 413, f"Request body exceeds {limit} bytes", {"connection": "close"})


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _reply(send: Send, status: int, detail: str, headers: dict[str, str]) -> None:
    body = json.dumps({"detail": detail}).encode()
    raw = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    raw += [(k.encode(), v.encode()) for k, v in headers.items()]
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": body})
