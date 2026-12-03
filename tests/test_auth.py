"""Tests for API key authentication and security headers."""

from httpx import AsyncClient

from tests.conftest import auth_headers


class TestAuth:
    async def test_health_no_auth_required(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/health")
        assert resp.status_code == 200

    async def test_queues_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/queues")
        assert resp.status_code == 401

    async def test_files_upload_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.post("/api/v1/files/upload")
        assert resp.status_code == 401

    async def test_logs_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/logs")
        assert resp.status_code == 401

    async def test_wrong_api_key(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/queues", headers={"Authorization": "Bearer wrong-key"})
        assert resp.status_code == 401

    async def test_valid_api_key(self, client: AsyncClient):
        resp = await client.get("/api/v1/queues", headers=auth_headers())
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
