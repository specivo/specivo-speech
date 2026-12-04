"""Liveness and readiness without a key, models, the operator's status and the OpenAPI document."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from specivo_speech.core.ids import new_id
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import workers
from tests import helpers
from tests.conftest import auth_headers, operator_headers, other_headers, store_key
from tests.v1 import create_job

STATUS_URL = "/v1/admin/status"


def _h(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


class TestProbes:
    async def test_healthz_says_only_ok(self, unauth_client: AsyncClient) -> None:
        resp = await unauth_client.get("/healthz")
        assert (resp.status_code, resp.json()) == (200, {"status": "ok"})

    async def test_readyz_checks_the_database_and_the_store(self, unauth_client: AsyncClient) -> None:
        resp = await unauth_client.get("/readyz")
        assert (resp.status_code, resp.json()) == (200, {"status": "ready"})

    async def test_readyz_fails_without_details(self, unauth_client: AsyncClient, monkeypatch) -> None:
        from specivo_speech.api.v1.services import status

        async def down() -> None:
            raise OSError("connection refused to db.internal:5432")

        monkeypatch.setattr(status, "ping", down)
        resp = await unauth_client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "not_ready"
        assert "db.internal" not in resp.text

    async def test_readyz_reuses_its_result_for_two_seconds(self, unauth_client: AsyncClient, monkeypatch) -> None:
        import asyncio

        from specivo_speech.api.v1.services import status

        calls: list[int] = []
        real = status.ping

        async def counted() -> None:
            calls.append(1)
            await asyncio.sleep(0.05)
            await real()

        monkeypatch.setattr(status, "ping", counted)
        answers = await asyncio.gather(*(unauth_client.get("/readyz") for _ in range(5)))
        assert [r.status_code for r in answers] == [200] * 5
        assert (await unauth_client.get("/readyz")).status_code == 200
        assert len(calls) == 1  # one probe at a time, then the cached result
        monkeypatch.setattr(status, "READY_CACHE_SECS", 0.0)
        assert (await unauth_client.get("/readyz")).status_code == 200
        assert len(calls) == 2


class TestModels:
    async def test_needs_a_key(self, unauth_client: AsyncClient) -> None:
        assert (await unauth_client.get("/v1/models")).status_code == 401

    async def test_lists_the_registry_as_data(self, client: AsyncClient) -> None:
        body = (await client.get("/v1/models", headers=auth_headers())).json()
        assert set(body) == {"data"}
        large = next(m for m in body["data"] if m["id"] == "whisper-large-v3")
        assert (large["engine"], large["languages"], large["default"]) == ("whisperx", ["multi"], True)
        assert large["capabilities"]["word_timestamps"] is True
        assert [m["id"] for m in body["data"] if m["default"]] == ["whisper-large-v3"]

    async def test_respects_the_enabled_list(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "enabled_models", "whisper-large-v3")
        body = (await client.get("/v1/models", headers=auth_headers())).json()
        assert [m["id"] for m in body["data"]] == ["whisper-large-v3"]

    async def test_query_parameters_are_refused(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/models?limit=5", headers=auth_headers())
        assert resp.status_code == 422
        (field,) = resp.json()["error"]["fields"]
        assert (field["location"], field["field"], field["code"]) == ("query", "limit", "unknown_field")


class TestAdminStatus:
    async def test_needs_a_key(self, unauth_client: AsyncClient) -> None:
        assert (await unauth_client.get(STATUS_URL)).status_code == 401

    @pytest.mark.parametrize("scope", ["read", "batch", "recognize", "admin"])
    async def test_needs_the_operator_scope(self, unauth_client: AsyncClient, north, scope: str) -> None:
        """A tenant's keys, its admin included, never see the whole deployment."""
        key = f"ssk_north-{scope}-key-for-the-status-test-0001"
        store_key(north, key, [scope], name=scope)
        resp = await unauth_client.get(STATUS_URL, headers=_h(key))
        assert resp.status_code == 403
        assert resp.json()["error"]["details"] == {"required_scope": "operator"}

    async def test_the_operator_sees_it(self, client: AsyncClient) -> None:
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert set(data) == {"workers", "jobs", "gpu_info", "disk_usage"}
        assert data["workers"] == [] and set(data["jobs"].values()) == {0}

    async def test_counts_jobs_of_every_tenant(self, client: AsyncClient) -> None:
        await create_job(client)
        await create_job(client, headers=other_headers())
        helpers.claim()
        data = (await client.get(STATUS_URL, headers=operator_headers())).json()
        assert (data["jobs"]["queued"], data["jobs"]["running"]) == (1, 1)

    async def test_lists_live_workers(self, client: AsyncClient) -> None:
        worker_id = new_id()
        with begin() as conn:
            workers.register(conn, workers.NewWorker(id=worker_id, kind="inference", host="node-1", version="0.1.0"))
            workers.update_state(conn, worker_id, state="idle", models=["gigaam-v4-ctc"])
        (worker,) = (await client.get(STATUS_URL, headers=operator_headers())).json()["workers"]
        assert (worker["id"], worker["state"], worker["models"]) == (str(worker_id), "idle", ["gigaam-v4-ctc"])

    async def test_gpu_and_disk_probes_run_off_the_event_loop(self, client: AsyncClient, monkeypatch) -> None:
        import threading

        from specivo_speech.api.v1.schemas.service import GpuInfo
        from specivo_speech.api.v1.services import status

        seen: list[int] = []

        def gpu() -> GpuInfo:
            seen.append(threading.get_ident())
            return GpuInfo(available=False)

        def disk(where: str):
            seen.append(threading.get_ident())

        monkeypatch.setattr(status, "_gpu_info", gpu)
        monkeypatch.setattr(status, "_disk_usage", disk)
        assert (await client.get(STATUS_URL, headers=operator_headers())).status_code == 200
        assert len(seen) == 2 and threading.get_ident() not in seen


class TestDocs:
    async def test_the_document(self, unauth_client: AsyncClient) -> None:
        doc = (await unauth_client.get("/v1/openapi.json")).json()
        assert doc["info"]["x-api-major"] == 1 and "/v1/transcriptions" in doc["paths"]

    async def test_switched_off(self, unauth_client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "api_docs_enabled", False)
        assert (await unauth_client.get("/v1/openapi.json")).status_code == 404

    @pytest.mark.parametrize("path", ["/docs", "/openapi.json", "/redoc"])
    async def test_no_framework_defaults(self, unauth_client: AsyncClient, path: str) -> None:
        assert (await unauth_client.get(path)).status_code == 404
