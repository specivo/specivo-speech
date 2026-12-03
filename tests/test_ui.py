"""Smoke tests for the web UI."""

from httpx import AsyncClient


class TestIndexPage:
    async def test_index_loads_without_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "Transcribe API" in resp.text

    async def test_index_contains_api_key(self, client: AsyncClient):
        resp = await client.get("/")
        assert resp.status_code == 200
        assert "test-api-key" in resp.text

    async def test_index_contains_upload_form(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/")
        assert "Upload File" in resp.text
        assert "queue_name" in resp.text or "queueName" in resp.text


class TestStaticFiles:
    async def test_bootstrap_css_served(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/static/vendor/bootstrap-5.3.3.min.css")
        assert resp.status_code == 200
        assert "text/css" in resp.headers["content-type"]

    async def test_bootstrap_js_served(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/static/vendor/bootstrap-5.3.3.bundle.min.js")
        assert resp.status_code == 200

    async def test_alpine_js_served(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/static/vendor/alpine-3.14.8.min.js")
        assert resp.status_code == 200
