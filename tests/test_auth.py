"""Key checks, their order and codes, and the headers every answer carries."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from specivo_speech.store.engine import begin
from tests.conftest import Tenant, auth_headers, store_key
from tests.v1 import error

NORTH_READ = "ssk_north-read-key-for-the-auth-tests-000001"


def _h(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _set_key(tenant: Tenant, key_id, **values) -> None:
    from sqlalchemy import update

    from specivo_speech.store import guard
    from specivo_speech.store.tables import api_keys

    with guard.unguarded(), begin() as conn:
        conn.execute(update(api_keys).where(api_keys.c.id == key_id).values(**values))


@asynccontextmanager
async def _client_from(settings, peer=("127.0.0.1", 123), root_path: str = "", raise_errors: bool = True):
    """A client of the API app from ``peer``, optionally under ``root_path``."""
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    app.dependency_overrides[get_settings] = lambda: settings
    transport = ASGITransport(app=app, client=peer, root_path=root_path, raise_app_exceptions=raise_errors)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()


class TestAuthentication:
    @pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-key"}, {"Authorization": "Basic x"}])
    async def test_without_a_valid_key_401_with_the_envelope(self, unauth_client: AsyncClient, headers) -> None:
        resp = await unauth_client.get("/v1/models", headers=headers)
        assert resp.status_code == 401
        assert resp.headers["www-authenticate"] == "Bearer"
        assert error(resp, 401)["code"] == "unauthorized"

    async def test_authentication_comes_before_validation(self, unauth_client: AsyncClient) -> None:
        resp = await unauth_client.get("/v1/jobs/not-a-uuid")
        assert resp.status_code == 401

    async def test_a_valid_key(self, client: AsyncClient) -> None:
        assert (await client.get("/v1/models", headers=auth_headers())).status_code == 200


class TestForbidden:
    async def test_a_missing_scope_names_the_scope(self, client: AsyncClient, north: Tenant) -> None:
        store_key(north, NORTH_READ, ["read"], name="read")
        resp = await client.post("/v1/transcriptions", json={}, headers=_h(NORTH_READ))
        assert resp.status_code == 403
        error = resp.json()["error"]
        assert (error["code"], error["details"]) == ("insufficient_scope", {"required_scope": "batch"})

    async def test_scope_comes_before_lookup(self, client: AsyncClient, north: Tenant) -> None:
        """A caller without the scope never learns whether an id exists."""
        store_key(north, NORTH_READ, ["read"], name="read")
        resp = await client.delete("/v1/jobs/01900000-0000-7000-8000-000000000009", headers=_h(NORTH_READ))
        assert (resp.status_code, resp.json()["error"]["code"]) == (403, "insufficient_scope")

    async def test_an_address_outside_the_keys_networks(self, client: AsyncClient, north: Tenant) -> None:
        key_id = store_key(north, NORTH_READ, ["read"], name="read")
        _set_key(north, key_id, allowed_cidrs=["192.0.2.0/24", "2001:db8::/32"])
        resp = await client.get("/v1/models", headers=_h(NORTH_READ))
        assert resp.status_code == 403
        error = resp.json()["error"]
        assert error["code"] == "address_not_allowed"
        assert "192.0.2" not in resp.text and "2001:db8" not in resp.text  # the networks are never echoed

    async def test_an_address_inside_the_keys_networks(self, north: Tenant, test_settings) -> None:
        from specivo_speech.api.main import app
        from specivo_speech.core.settings import get_settings

        key_id = store_key(north, NORTH_READ, ["read"], name="read")
        _set_key(north, key_id, allowed_cidrs=["192.0.2.0/24"])
        app.dependency_overrides[get_settings] = lambda: test_settings
        transport = ASGITransport(app=app, client=("192.0.2.10", 40000))
        try:
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                assert (await ac.get("/v1/models", headers=_h(NORTH_READ))).status_code == 200
        finally:
            app.dependency_overrides.clear()

    async def test_a_key_with_rate_limits_is_refused(self, client: AsyncClient, north: Tenant) -> None:
        key_id = store_key(north, NORTH_READ, ["read"], name="read")
        _set_key(north, key_id, rate_limits={"requests_per_minute": 60})
        resp = await client.get("/v1/models", headers=_h(NORTH_READ))
        assert (resp.status_code, resp.json()["error"]["code"]) == (403, "forbidden")

    async def test_a_local_only_key_from_loopback(self, client: AsyncClient, north: Tenant) -> None:
        key_id = store_key(north, NORTH_READ, ["read"], name="read")
        _set_key(north, key_id, local_only=True)
        assert (await client.get("/v1/models", headers=_h(NORTH_READ))).status_code == 200

    @pytest.mark.parametrize(
        "header",
        [
            {"X-Forwarded-For": "127.0.0.1"},
            {"X-Forwarded-For": "198.51.100.4, 127.0.0.1"},
            {"Forwarded": "for=127.0.0.1"},
        ],
        ids=["xff-loopback", "xff-appended", "forwarded"],
    )
    async def test_a_local_only_key_with_a_forwarding_header(self, client: AsyncClient, north: Tenant, header) -> None:
        """A request that went through a proxy (or claims to) is never local, whatever it says."""
        key_id = store_key(north, NORTH_READ, ["read"], name="read")
        _set_key(north, key_id, local_only=True)
        resp = await client.get("/v1/models", headers={**_h(NORTH_READ), **header})
        assert (resp.status_code, resp.json()["error"]["code"]) == (403, "address_not_allowed")

    async def test_a_local_only_key_from_another_peer(self, north: Tenant, test_settings) -> None:
        key_id = store_key(north, NORTH_READ, ["read"], name="read")
        _set_key(north, key_id, local_only=True)
        async with _client_from(test_settings, ("192.0.2.10", 40000)) as ac:
            resp = await ac.get("/v1/models", headers=_h(NORTH_READ))
        assert (resp.status_code, resp.json()["error"]["code"]) == (403, "address_not_allowed")

    async def test_a_revoked_key(self, client: AsyncClient, north: Tenant) -> None:
        key_id = store_key(north, NORTH_READ, ["read"], name="read")
        _set_key(north, key_id, revoked_at=datetime.now(UTC))
        assert (await client.get("/v1/models", headers=_h(NORTH_READ))).status_code == 401


class TestHeaders:
    async def test_every_v1_answer_is_not_cached(self, client: AsyncClient) -> None:
        for resp in (
            await client.get("/v1/models", headers=auth_headers()),
            await client.get("/v1/models"),
            await client.get("/v1/nothing-here", headers=auth_headers()),
        ):
            assert resp.headers["cache-control"] == "no-store"

    async def test_a_request_id_is_kept_when_given(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/models", headers={**auth_headers(), "X-Request-Id": "trace-0001"})
        assert resp.headers["x-request-id"] == "trace-0001"

    async def test_x_robots_tag(self, unauth_client: AsyncClient) -> None:
        for path in ("/healthz", "/robots.txt", "/v1/models"):
            assert (await unauth_client.get(path)).headers.get("x-robots-tag") == "noindex, nofollow"

    async def test_nosniff_on_every_answer(self, unauth_client: AsyncClient) -> None:
        for path in ("/healthz", "/robots.txt", "/v1/models", "/v1/nothing-here"):
            assert (await unauth_client.get(path)).headers.get("x-content-type-options") == "nosniff"

    async def test_an_unexpected_error_gets_the_same_headers(self, north: Tenant, test_settings, monkeypatch) -> None:
        from specivo_speech.api.v1.routers import service

        def broken(snap):
            raise RuntimeError("bug")

        monkeypatch.setattr(service.capabilities, "models", broken)
        store_key(north, NORTH_READ, ["read"], name="read")
        async with _client_from(test_settings, raise_errors=False) as ac:
            resp = await ac.get("/v1/models", headers={**_h(NORTH_READ), "X-Request-Id": "trace-0500"})
        assert error(resp, 500)["code"] == "internal_error"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-robots-tag"] == "noindex, nofollow"
        assert resp.headers["x-request-id"] == "trace-0500"

    async def test_robots_txt_disallow_all(self, unauth_client: AsyncClient) -> None:
        resp = await unauth_client.get("/robots.txt")
        assert resp.status_code == 200 and "Disallow: /" in resp.text

    async def test_a_wrong_method_is_405_with_allow(self, client: AsyncClient) -> None:
        resp = await client.put("/v1/models", headers=auth_headers())
        assert resp.status_code == 405
        assert resp.headers["allow"] == "GET"
        assert resp.json()["error"]["code"] == "method_not_allowed"

    async def test_an_unknown_path_is_404_with_the_envelope(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/nothing-here", headers=auth_headers())
        assert (resp.status_code, resp.json()["error"]["code"]) == (404, "not_found")


class TestNoOldRoutes:
    @pytest.mark.parametrize(
        "path", ["/api/v1/health", "/api/v1/models", "/api/v1/files/upload", "/api/v1/admin/status", "/redoc"]
    )
    async def test_gone(self, client: AsyncClient, path: str) -> None:
        resp = await client.get(path, headers=auth_headers())
        assert resp.status_code == 404


class TestNoCors:
    async def test_no_cors_headers_on_a_cross_origin_request(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/models", headers={**auth_headers(), "Origin": "https://example.com"})
        assert resp.status_code == 200
        assert "access-control-allow-origin" not in resp.headers

    async def test_preflight_is_not_answered(self, unauth_client: AsyncClient) -> None:
        resp = await unauth_client.options(
            "/v1/models", headers={"Origin": "https://example.com", "Access-Control-Request-Method": "POST"}
        )
        assert "access-control-allow-origin" not in resp.headers
        assert resp.status_code in (401, 405)


class TestNoWebPages:
    @pytest.mark.parametrize("path", ["/", "/settings", "/static/vendor/bootstrap-5.3.3.min.css"])
    async def test_no_html_pages_or_static_files(self, unauth_client: AsyncClient, path: str) -> None:
        resp = await unauth_client.get(path)
        assert resp.status_code == 404
        assert "text/html" not in resp.headers.get("content-type", "")

    async def test_no_route_mentions_shutdown(self) -> None:
        from specivo_speech.api.main import app

        assert not [r for r in app.routes if "shutdown" in getattr(r, "path", "")]


class TestUnderARootPath:
    """Served under ``ROOT_PATH`` (``/speech``): the same headers and limits."""

    async def test_no_store_and_nosniff(self, north: Tenant, test_settings) -> None:
        store_key(north, NORTH_READ, ["read"], name="read")
        async with _client_from(test_settings, root_path="/speech") as ac:
            resp = await ac.get("/speech/v1/models", headers=_h(NORTH_READ))
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"

    async def test_an_upload_over_the_limit_is_413(self, north: Tenant, test_settings) -> None:
        settings = test_settings.model_copy(update={"max_upload_bytes": 10})
        store_key(north, NORTH_READ, ["batch"], name="read")
        body = b"x" * (2 * 1024 * 1024)
        headers = {**_h(NORTH_READ), "Content-Type": "multipart/form-data; boundary=x"}
        async with _client_from(settings, root_path="/speech") as ac:
            resp = await ac.post("/speech/v1/files", content=body, headers=headers)
        assert error(resp, 413)["code"] == "too_large"

    async def test_too_many_uploads_is_503(self, north: Tenant, test_settings) -> None:
        from specivo_speech.api.main import app

        settings = test_settings.model_copy(update={"max_concurrent_uploads": 1})
        store_key(north, NORTH_READ, ["batch"], name="read")
        limits = _upload_limits(app)
        headers = {**_h(NORTH_READ), "Content-Type": "multipart/form-data; boundary=x"}
        limits.active = 1  # one upload in progress
        try:
            async with _client_from(settings, root_path="/speech") as ac:
                resp = await ac.post("/speech/v1/files", content=b"--x--", headers=headers)
        finally:
            limits.active = 0
        assert error(resp, 503)["code"] == "busy"
        assert resp.headers["retry-after"] == "5"


def _upload_limits(app):
    """The app's ``UploadLimits`` instance (the middleware stack is built on first use)."""
    from specivo_speech.api.upload_limits import UploadLimits

    if app.middleware_stack is None:
        app.middleware_stack = app.build_middleware_stack()
    layer = app.middleware_stack
    while layer is not None and not isinstance(layer, UploadLimits):
        layer = getattr(layer, "app", None)
    assert layer is not None
    return layer
