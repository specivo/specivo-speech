"""Tests for the health endpoint."""

from httpx import AsyncClient


class TestHealth:
    async def test_health_returns_200(self, client: AsyncClient):
        resp = await client.get("/api/v1/health")
        assert resp.status_code == 200

    async def test_health_response_structure(self, client: AsyncClient):
        resp = await client.get("/api/v1/health")
        data = resp.json()

        assert "daemon_status" in data
        assert "models_loaded" in data
        assert "gpu_info" in data
        assert "disk_usage" in data
        assert "queue_summary" in data
        assert "file_summary" in data

    async def test_health_default_daemon_status(self, client: AsyncClient):
        resp = await client.get("/api/v1/health")
        data = resp.json()

        assert data["daemon_status"] == "stopped"
        assert data["models_loaded"] is False
        assert data["current_file_id"] is None

    async def test_health_gpu_info_structure(self, client: AsyncClient):
        resp = await client.get("/api/v1/health")
        gpu = resp.json()["gpu_info"]

        assert "available" in gpu
        assert isinstance(gpu["available"], bool)

    async def test_health_queue_summary_zeros(self, client: AsyncClient):
        resp = await client.get("/api/v1/health")
        qs = resp.json()["queue_summary"]

        assert qs["active"] == 0
        assert qs["paused"] == 0
        assert qs["completed"] == 0
        assert qs["archived"] == 0

    async def test_health_file_summary_zeros(self, client: AsyncClient):
        resp = await client.get("/api/v1/health")
        fs = resp.json()["file_summary"]

        for status in ["pending", "converting", "transcribing", "aligning", "diarizing", "completed", "failed"]:
            assert fs[status] == 0
