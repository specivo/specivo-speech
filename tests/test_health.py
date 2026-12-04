"""Liveness without a key, the service details behind the operator scope."""

import pytest
from httpx import AsyncClient

from specivo_speech.core.ids import new_id
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import workers
from tests import helpers
from tests.conftest import auth_headers, operator_headers, store_key, upload_file

STATUS_URL = "/api/v1/admin/status"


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

    @pytest.mark.parametrize("scope", ["read", "batch", "recognize", "admin"])
    async def test_needs_the_operator_scope(self, unauth_client: AsyncClient, north, scope: str):
        """A tenant's keys, its admin included, never see the whole deployment."""
        key = f"ssk_north-{scope}-key-for-the-status-test-0001"
        store_key(north, key, [scope], name=scope)
        resp = await unauth_client.get(STATUS_URL, headers=_h(key))
        assert resp.status_code == 403
        assert "operator" in resp.json()["detail"]

    async def test_tenant_admin_gets_403_and_the_operator_200(self, client: AsyncClient):
        assert (await client.get(STATUS_URL, headers=auth_headers())).status_code == 403
        assert (await client.get(STATUS_URL, headers=operator_headers())).status_code == 200

    async def test_structure_and_defaults(self, client: AsyncClient):
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert set(data) == {"workers", "jobs", "gpu_info", "disk_usage"}
        assert data["workers"] == []
        assert set(data["jobs"].values()) == {0}
        assert isinstance(data["gpu_info"]["available"], bool)

    async def test_counts_jobs_of_every_tenant(self, client: AsyncClient):
        from tests.conftest import other_headers

        await upload_file(client)
        await upload_file(client, headers=other_headers())
        helpers.claim()
        data = (await client.get(STATUS_URL, headers=operator_headers())).json()
        assert data["jobs"]["queued"] == 1
        assert data["jobs"]["running"] == 1

    async def test_lists_live_workers(self, client: AsyncClient):
        worker_id = new_id()
        with begin() as conn:
            workers.register(conn, workers.NewWorker(id=worker_id, kind="inference", host="node-1", version="0.1.0"))
            workers.update_state(conn, worker_id, state="idle", models=["gigaam-v4-ctc"])
        (worker,) = (await client.get(STATUS_URL, headers=operator_headers())).json()["workers"]
        assert worker["id"] == str(worker_id)
        assert (worker["state"], worker["models"]) == ("idle", ["gigaam-v4-ctc"])

    async def test_gpu_and_disk_probes_run_off_the_event_loop(self, client: AsyncClient, monkeypatch):
        import threading

        from specivo_speech.api.routers import admin
        from specivo_speech.api.schemas import GpuInfo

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
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert resp.status_code == 200
        assert len(seen) == 2 and loop_thread not in seen
