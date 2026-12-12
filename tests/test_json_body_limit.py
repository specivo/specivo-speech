"""The size limit of every request body that is not an upload or recognize audio
(``api.upload_limits.JsonBodyLimit``): a JSON body is read before the key is checked, so the
limit has to come before both.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

import pytest
from fastapi.routing import APIRoute

from specivo_speech.api.main import OWN_BODY_LIMITS, app
from specivo_speech.api.v1.openapi import ROUTERS
from specivo_speech.api.v1.services.forms import MAX_JSON_BODY

_ID = "00000000-0000-7000-8000-000000000000"
_CHUNK = 16 * 1024
# The routes FastAPI itself reads a body for.
_BODY_ROUTES = sorted(
    (method, "/v1" + route.path.replace("{endpoint_id}", _ID))
    for router in ROUTERS
    for route in router.routes
    if isinstance(route, APIRoute) and route.body_field is not None
    for method in route.methods or ()
)


class _Client:
    """One request with an endless body, and how much of it the app took."""

    def __init__(self, method: str, path: str, *headers: tuple[bytes, bytes], kind: bytes = b"application/json"):
        self.scope: dict[str, Any] = {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"test"), (b"content-type", kind), *headers],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
            "scheme": "http",
            "http_version": "1.1",
        }
        self.taken = 0
        self.sent: list[MutableMapping[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        self.taken += _CHUNK
        assert self.taken <= 100 * MAX_JSON_BODY, "the body is read without a limit"
        return {"type": "http.request", "body": b" " * _CHUNK, "more_body": True}

    async def send(self, message: MutableMapping[str, Any]) -> None:
        self.sent.append(message)

    async def status(self) -> int:
        await app(self.scope, self.receive, self.send)
        return self.sent[0]["status"]


def test_the_routes_with_a_body_are_known() -> None:
    paths = {path for _, path in _BODY_ROUTES}
    assert {"/v1/vendor-credentials", "/v1/webhook-endpoints"} <= paths
    assert not paths & OWN_BODY_LIMITS


@pytest.mark.parametrize(("method", "path"), _BODY_ROUTES)
async def test_a_chunked_body_without_a_key_is_cut_off(method: str, path: str) -> None:
    client = _Client(method, path)
    assert await client.status() == 413
    assert client.taken <= MAX_JSON_BODY + _CHUNK
    assert b'"too_large"' in client.sent[1]["body"]


async def test_a_declared_length_is_refused_unread() -> None:
    client = _Client("POST", "/v1/webhook-endpoints", (b"content-length", str(MAX_JSON_BODY + 1).encode()))
    assert await client.status() == 413
    assert client.taken == 0


@pytest.mark.parametrize("path", sorted(OWN_BODY_LIMITS))
async def test_uploads_and_recognize_keep_their_own_limits(path: str) -> None:
    """More than a JSON body holds is not refused for that: without a key these answer 401,
    or 404 where the route is another process's."""
    client = _Client("POST", path, (b"content-length", str(MAX_JSON_BODY * 10).encode()), kind=b"audio/wav")
    assert await client.status() in {401, 404}
