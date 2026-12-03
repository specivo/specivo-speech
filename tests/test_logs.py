"""Tests for log endpoints."""

from httpx import AsyncClient

from tests.conftest import auth_headers, upload_file


class TestLogs:
    async def test_list_logs_empty(self, client: AsyncClient):
        resp = await client.get("/api/v1/logs", headers=auth_headers())
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_list_logs_after_upload(self, client: AsyncClient):
        await upload_file(client, "log-test-q")

        resp = await client.get("/api/v1/logs", headers=auth_headers())
        logs = resp.json()
        assert len(logs) == 1
        assert logs[0]["event"] == "file_uploaded"

    async def test_filter_by_event(self, client: AsyncClient):
        await upload_file(client, "event-filter-q")

        resp = await client.get("/api/v1/logs", params={"event": "file_uploaded"}, headers=auth_headers())
        assert len(resp.json()) == 1

        resp2 = await client.get("/api/v1/logs", params={"event": "nonexistent"}, headers=auth_headers())
        assert len(resp2.json()) == 0

    async def test_filter_by_level(self, client: AsyncClient):
        await upload_file(client, "level-filter-q")

        resp = await client.get("/api/v1/logs", params={"level": "info"}, headers=auth_headers())
        assert len(resp.json()) == 1

        resp2 = await client.get("/api/v1/logs", params={"level": "error"}, headers=auth_headers())
        assert len(resp2.json()) == 0

    async def test_filter_by_file_id(self, client: AsyncClient):
        f1 = await upload_file(client, "fid-filter-q", filename="a.mp3")
        await upload_file(client, "fid-filter-q", filename="b.mp3")

        resp = await client.get(
            "/api/v1/logs",
            params={"file_id": f1["file_id"]},
            headers=auth_headers(),
        )
        logs = resp.json()
        assert len(logs) == 1
        assert logs[0]["data"]["original_name"] == "a.mp3"

    async def test_limit(self, client: AsyncClient):
        for i in range(5):
            await upload_file(client, f"limit-q-{i}")

        resp = await client.get("/api/v1/logs", params={"limit": 2}, headers=auth_headers())
        assert len(resp.json()) == 2

    async def test_limit_max_1000(self, client: AsyncClient):
        resp = await client.get("/api/v1/logs", params={"limit": 9999}, headers=auth_headers())
        assert resp.status_code == 422

    async def test_file_specific_logs(self, client: AsyncClient):
        f = await upload_file(client, "file-logs-q")
        resp = await client.get(f"/api/v1/files/{f['file_id']}/logs", headers=auth_headers())
        assert resp.status_code == 200
        assert len(resp.json()) == 1
