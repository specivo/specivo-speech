"""Liveness without a key, the service details behind the admin scope."""

import psycopg2
import pytest
from httpx import AsyncClient

from specivo_speech.core import keys
from tests.conftest import TEST_PG_DSN, auth_headers, create_queue, upload_file

STATUS_URL = "/api/v1/admin/status"


@pytest.fixture
def pg(db_session):
    conn = psycopg2.connect(TEST_PG_DSN)
    yield conn
    conn.close()


def _h(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


class TestLiveness:
    async def test_health_without_key_says_only_ok(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    async def test_health_with_a_key_says_no_more(self, client: AsyncClient):
        resp = await client.get("/api/v1/health", headers=auth_headers())
        assert resp.json() == {"status": "ok"}


class TestAdminStatus:
    async def test_needs_a_key(self, unauth_client: AsyncClient):
        assert (await unauth_client.get(STATUS_URL)).status_code == 401

    @pytest.mark.parametrize("scope", ["read", "batch", "recognize"])
    async def test_needs_the_admin_scope(self, unauth_client: AsyncClient, pg, scope: str):
        key = keys.create_client(pg, f"no-admin-{scope}", [scope])
        resp = await unauth_client.get(STATUS_URL, headers=_h(key))
        assert resp.status_code == 403
        assert "admin" in resp.json()["detail"]

    async def test_structure_and_defaults(self, client: AsyncClient):
        resp = await client.get(STATUS_URL, headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert set(data) == {
            "daemon_status",
            "models_loaded",
            "current_file_id",
            "gpu_info",
            "disk_usage",
            "queue_summary",
            "file_summary",
        }
        assert data["daemon_status"] == "stopped"
        assert data["models_loaded"] is False
        assert data["current_file_id"] is None
        assert isinstance(data["gpu_info"]["available"], bool)
        assert data["queue_summary"] == {"active": 0, "paused": 0, "completed": 0, "archived": 0}
        assert set(data["file_summary"].values()) == {0}

    async def test_counts_queues_and_files(self, client: AsyncClient):
        q = await create_queue(client, "status-queue")
        await upload_file(client, q["name"])
        data = (await client.get(STATUS_URL, headers=auth_headers())).json()
        assert data["queue_summary"]["active"] == 1
        assert data["file_summary"]["pending"] == 1

    async def test_gpu_and_disk_probes_run_off_the_event_loop(self, client: AsyncClient, monkeypatch):
        import threading

        from specivo_speech.api.models import GpuInfo
        from specivo_speech.api.routers import admin

        loop_thread = threading.get_ident()
        seen: list[int] = []

        def gpu() -> GpuInfo:
            seen.append(threading.get_ident())
            return GpuInfo(available=False)

        def disk(path: str):
            seen.append(threading.get_ident())
            return None

        monkeypatch.setattr(admin, "_get_gpu_info", gpu)
        monkeypatch.setattr(admin, "_get_disk_usage", disk)
        resp = await client.get(STATUS_URL, headers=auth_headers())
        assert resp.status_code == 200
        assert len(seen) == 2 and loop_thread not in seen
