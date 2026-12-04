"""Upload limits applied before the body is read (``api/upload_limits.py``)."""

from __future__ import annotations

import asyncio
from collections.abc import MutableMapping
from typing import Any

import pytest

from specivo_speech.api.upload_limits import MULTIPART_OVERHEAD, UploadLimits

PATH = "/v1/files"
MULTIPART = (b"content-type", b"multipart/form-data; boundary=x")


class _App:
    """Reads the whole body, then answers 201; ``hold`` keeps it inside until set."""

    def __init__(self, hold: asyncio.Event | None = None) -> None:
        self.hold = hold
        self.read = 0
        self.called = 0

    async def __call__(self, scope, receive, send) -> None:
        self.called += 1
        if self.hold is not None:
            await self.hold.wait()
        while True:
            message = await receive()
            self.read += len(message.get("body", b""))
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 201, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _scope(
    path: str = PATH, length: int | None = None, method: str = "POST", content_type: tuple = MULTIPART
) -> dict[str, Any]:
    headers = [content_type] if length is None else [content_type, (b"content-length", str(length).encode())]
    return {"type": "http", "method": method, "path": path, "headers": headers}


def _chunks(count: int, size: int):
    messages = [{"type": "http.request", "body": b"a" * size, "more_body": i < count - 1} for i in range(count)]

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    return receive


async def _call(limits: UploadLimits, scope: dict[str, Any], receive) -> tuple[int, dict[bytes, bytes]]:
    sent: list[MutableMapping[str, Any]] = []

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    await limits(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"])


def _limits(app: _App, max_body: int = 10, max_active: int = 2) -> UploadLimits:
    return UploadLimits(app, paths={PATH}, max_body=lambda: max_body, max_active=lambda: max_active)


async def test_a_declared_length_over_the_limit_is_refused_unread() -> None:
    app = _App()
    status, headers = await _call(_limits(app), _scope(length=10 + MULTIPART_OVERHEAD + 1), _chunks(1, 5))
    assert status == 413
    assert headers[b"connection"] == b"close"
    assert app.called == 0


async def test_answers_carry_the_error_envelope() -> None:
    import json

    sent: list[MutableMapping[str, Any]] = []

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    await _limits(_App())(_scope(length=10 + MULTIPART_OVERHEAD + 1), _chunks(1, 5), send)
    body = json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))
    assert body["error"]["code"] == "too_large"


async def test_a_chunked_body_is_cut_off_at_the_limit() -> None:
    app = _App()
    chunk = MULTIPART_OVERHEAD // 4
    status, _ = await _call(_limits(app), _scope(), _chunks(100, chunk))
    assert status == 413
    assert app.read <= 10 + MULTIPART_OVERHEAD  # not read to its end


async def test_a_body_within_the_limit_passes() -> None:
    app = _App()
    status, _ = await _call(_limits(app), _scope(length=8), _chunks(2, 4))
    assert (status, app.read) == (201, 8)


async def test_other_requests_are_not_limited() -> None:
    json_body = (b"content-type", b"application/json")
    for scope in (_scope(path="/v1/jobs/x/retry"), _scope(method="GET"), _scope(content_type=json_body)):
        app = _App()
        status, _ = await _call(_limits(app, max_body=0), scope, _chunks(3, MULTIPART_OVERHEAD))
        assert status == 201


async def test_too_many_uploads_at_once_get_503_with_retry_after() -> None:
    hold = asyncio.Event()
    app = _App(hold)
    limits = _limits(app, max_active=1)
    first = asyncio.create_task(_call(limits, _scope(length=4), _chunks(1, 4)))
    while app.called == 0:
        await asyncio.sleep(0)
    status, headers = await _call(limits, _scope(length=4), _chunks(1, 4))
    assert status == 503 and headers[b"retry-after"] == b"5"
    hold.set()
    assert (await first)[0] == 201
    assert limits.active == 0
    assert (await _call(limits, _scope(length=4), _chunks(1, 4)))[0] == 201


async def test_an_app_error_with_a_body_in_limits_propagates() -> None:
    async def broken(scope, receive, send) -> None:
        raise RuntimeError("bug")

    limits = UploadLimits(broken, paths={PATH}, max_body=lambda: 10, max_active=lambda: 1)
    with pytest.raises(RuntimeError):
        await _call(limits, _scope(length=4), _chunks(1, 4))
    assert limits.active == 0
