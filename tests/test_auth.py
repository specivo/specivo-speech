"""Tests for API key authentication and security headers."""

import pytest
from httpx import AsyncClient

from tests.conftest import auth_headers


class TestAuth:
    async def test_health_no_auth_required(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/health")
        assert resp.status_code == 200

    async def test_models_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/models")
        assert resp.status_code == 401

    async def test_files_upload_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.post("/api/v1/files/upload")
        assert resp.status_code == 401

    @pytest.mark.parametrize("path", ["/api/v1/queues", "/api/v1/logs", "/api/v1/settings"])
    async def test_removed_routes_are_gone(self, client: AsyncClient, path: str):
        resp = await client.get(path, headers=auth_headers())
        assert resp.status_code == 404

    async def test_wrong_api_key(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/models", headers={"Authorization": "Bearer wrong-key"})
        assert resp.status_code == 401

    async def test_valid_api_key(self, client: AsyncClient):
        resp = await client.get("/api/v1/models", headers=auth_headers())
        assert resp.status_code == 200


class TestSecurityHeaders:
    async def test_x_robots_tag_on_health(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/health")
        assert resp.headers.get("x-robots-tag") == "noindex, nofollow"

    async def test_x_robots_tag_on_robots_txt(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/robots.txt")
        assert resp.headers.get("x-robots-tag") == "noindex, nofollow"

    async def test_robots_txt_disallow_all(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/robots.txt")
        assert resp.status_code == 200
        assert "Disallow: /" in resp.text

    async def test_swagger_docs_disabled(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/docs")
        assert resp.status_code == 404

    async def test_redoc_disabled(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/redoc")
        assert resp.status_code == 404

    async def test_openapi_json_disabled(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/openapi.json")
        assert resp.status_code == 404


class TestNoCors:
    async def test_no_cors_headers_on_a_cross_origin_request(self, client: AsyncClient):
        resp = await client.get("/api/v1/models", headers={**auth_headers(), "Origin": "https://example.com"})
        assert resp.status_code == 200
        assert "access-control-allow-origin" not in resp.headers
        assert "access-control-allow-credentials" not in resp.headers

    async def test_preflight_is_not_answered(self, unauth_client: AsyncClient):
        resp = await unauth_client.options(
            "/api/v1/models",
            headers={"Origin": "https://example.com", "Access-Control-Request-Method": "POST"},
        )
        assert "access-control-allow-origin" not in resp.headers
        assert resp.status_code in (401, 405)


class TestNoWebPages:
    @pytest.mark.parametrize(
        "path",
        ["/", "/settings", "/files/00000000-0000-0000-0000-000000000000", "/static/vendor/bootstrap-5.3.3.min.css"],
    )
    async def test_no_html_pages_or_static_files(self, unauth_client: AsyncClient, path: str):
        resp = await unauth_client.get(path)
        assert resp.status_code == 404
        assert "text/html" not in resp.headers.get("content-type", "")


class TestNoMachineControl:
    async def test_no_shutdown_endpoint(self, client: AsyncClient):
        resp = await client.post("/api/v1/admin/shutdown", json={}, headers=auth_headers())
        assert resp.status_code in (404, 405)

    async def test_no_route_mentions_shutdown(self):
        from specivo_speech.api.main import app

        paths = [getattr(r, "path", "") for r in app.routes]
        assert not [p for p in paths if "shutdown" in p]
