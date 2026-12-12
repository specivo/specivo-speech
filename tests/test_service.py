"""Liveness and readiness without a key, capabilities and models, the operator's status and the OpenAPI document."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, update

from specivo_speech.api.v1.schemas.admin import WorkerStatus
from specivo_speech.core.ids import new_id
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import workers
from specivo_speech.store.tables import workers as workers_table
from tests import helpers
from tests.conftest import auth_headers, operator_headers, other_headers, store_key
from tests.v1 import create_job

STATUS_URL = "/v1/admin/status"
# A pool with nothing queued (fields added in 0.3.0).
IDLE = {"queued_audio_secs": 0.0, "oldest_wait_secs": 0.0}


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
        monkeypatch.setattr(status.READY, "ttl_secs", 0.0)
        assert (await unauth_client.get("/readyz")).status_code == 200
        assert len(calls) == 2


class TestModels:
    async def test_needs_a_key(self, unauth_client: AsyncClient) -> None:
        assert (await unauth_client.get("/v1/models")).status_code == 401

    async def test_lists_what_the_running_workers_installed(self, client: AsyncClient) -> None:
        body = (await client.get("/v1/models", headers=auth_headers())).json()
        assert set(body) == {"data"}
        assert {m["id"] for m in body["data"]} == set(helpers.TEST_MODELS)
        thai = next(m for m in body["data"] if m["id"] == "whisper-th-large-v3-combined")
        assert (thai["kind"], thai["languages"], thai["tier"], thai["pools"]) == (
            "recognizer",
            ["th"],
            "accurate",
            ["inference"],
        )
        assert thai["licence"]["weights"] == "Apache-2.0" and thai["size_bytes"] > 3_000_000_000
        assert thai["capabilities"]["language_detection"] is False

    async def test_each_model_shows_its_licence_and_class(self, client: AsyncClient) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(delete(workers_table))
        helpers.register_inference_worker(
            ["whisper-small", "silero-vad-v6", "voxpopuli-base-10k-fr", "wav2vec2-large-xlsr-hindi"]
        )
        body = (await client.get("/v1/models", headers=auth_headers())).json()
        licences = {m["id"]: (m["licence"]["weights"], m["licence"]["use"]) for m in body["data"]}
        assert licences == {
            "whisper-small": ("MIT", "commercial"),
            "silero-vad-v6": ("MIT", "commercial"),
            "voxpopuli-base-10k-fr": ("CC-BY-NC-4.0", "non_commercial"),
            "wav2vec2-large-xlsr-hindi": (None, "unknown"),
        }
        assert all("commercial_use" not in m["licence"] for m in body["data"])
        caps = (await client.get("/v1/capabilities", headers=auth_headers())).json()
        vox = next(m for m in caps["models"] if m["id"] == "voxpopuli-base-10k-fr")
        assert (vox["licence"]["weights"], vox["licence"]["use"]) == ("CC-BY-NC-4.0", "non_commercial")
        french = next(c for c in caps["languages"] if c["code"] == "fr")
        assert french["aligners"] == ["voxpopuli-base-10k-fr"], "routed like any other installed aligner"

    async def test_a_stopped_or_silent_worker_does_not_count(self, client: AsyncClient) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(update(workers_table).values(heartbeat_at=datetime.now(UTC) - timedelta(hours=1)))
        assert (await client.get("/v1/models", headers=auth_headers())).json() == {"data": []}


class TestCapabilities:
    async def test_needs_a_key(self, unauth_client: AsyncClient) -> None:
        assert (await unauth_client.get("/v1/capabilities")).status_code == 401

    async def test_the_coverage_table_matches_what_runs(self, client: AsyncClient) -> None:
        body = (await client.get("/v1/capabilities", headers=auth_headers())).json()
        assert body["pools"] == [{"name": "inference", "available": "now", "workers": 1}]
        assert {m["id"] for m in body["models"]} == set(helpers.TEST_MODELS)
        languages = {item["code"]: item for item in body["languages"]}
        assert languages["th"]["recognizers"] == ["whisper-th-large-v3-combined", "whisper-small", "whisper-large-v3"]
        assert languages["th"]["aligners"] == ["wav2vec2-large-xlsr-53-th"] and languages["th"]["language_id"]
        assert languages["ru"]["recognizers"][0] == "gigaam-v4-ctc"
        assert languages["de"]["aligners"] == [], "a recogniser covers German, no aligner is installed for it"
        assert body["tiers"] == ["fast", "balanced", "accurate"]
        assert body["features"]["diarization"] and body["features"]["word_timings"]
        assert body["transcript_format_versions"] == [1]

    async def test_only_the_models_every_inference_worker_has_are_routed_to(
        self, client: AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Any inference worker may claim a job: a model only one of them has could fail there.
        helpers.register_inference_worker(["whisper-small", "whisper-medium", "silero-vad-v6"])
        helpers.register_inference_worker(["whisper-medium"], pool="other")  # claims no transcription
        with caplog.at_level("WARNING", logger="api.capabilities"):
            body = (await client.get("/v1/capabilities", headers=auth_headers())).json()
        assert {p["name"]: p["workers"] for p in body["pools"]} == {"inference": 2, "other": 1}
        assert {m["id"] for m in body["models"]} == {"whisper-small", "silero-vad-v6"}
        assert all(m["pools"] == ["inference"] for m in body["models"])
        assert "whisper-medium" in caplog.text and "Install these on every inference worker" in caplog.text

    async def test_no_worker_no_models(self, client: AsyncClient) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(delete(workers_table))
        body = (await client.get("/v1/capabilities", headers=auth_headers())).json()
        assert (body["models"], body["languages"], body["pools"]) == ([], [], [])
        assert body["features"]["diarization"] is False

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
        from specivo_speech.core.release import release_version

        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert set(data) == {"version", "database", "blob_store", "pools", "workers"}
        assert data["version"] == release_version()
        assert set(data["database"]) == {"status", "latency_ms"}
        assert data["database"]["status"] == "ok" and data["database"]["latency_ms"] >= 0
        assert (data["blob_store"]["kind"], data["blob_store"]["status"]) == ("local", "ok")
        assert data["pools"] == [
            {"name": "media", "queued": 0, "running": 0, "expired_leases": 0, "workers": 0, **IDLE},
            {"name": "inference", "queued": 0, "running": 0, "expired_leases": 0, "workers": 1, **IDLE},
        ]
        (worker,) = data["workers"]
        assert (worker["kind"], worker["pools"], worker["state"], worker["version"]) == (
            "inference",
            ["inference"],
            "idle",
            "0.1.0",
        )
        assert (worker["installed_models"], worker["loaded_models"]) == (list(helpers.TEST_MODELS), [])

    async def test_names_no_host_or_path(self, client: AsyncClient, test_settings) -> None:
        """Workers register their host name; the store has a directory. Neither is shown."""
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert "node-1" not in resp.text and str(test_settings.blob_local_dir) not in resp.text
        data = resp.json()
        assert set(data["blob_store"]) == {"kind", "status", "latency_ms"}
        assert all(set(w) == set(WorkerStatus.model_fields) for w in data["workers"])

    async def test_counts_open_jobs_of_every_tenant_by_pool(self, client: AsyncClient) -> None:
        await create_job(client)
        await create_job(client, headers=other_headers())
        job = helpers.claim()
        pools = {p["name"]: p for p in (await client.get(STATUS_URL, headers=operator_headers())).json()["pools"]}
        assert sum(p["queued"] for p in pools.values()) == 1
        assert pools[job.pool]["running"] == 1
        assert sum(p["expired_leases"] for p in pools.values()) == 0

    async def test_counts_expired_leases(self, client: AsyncClient) -> None:
        await create_job(client)
        job = helpers.claim(lease_secs=-1)
        pool = next(
            p
            for p in (await client.get(STATUS_URL, headers=operator_headers())).json()["pools"]
            if p["name"] == job.pool
        )
        assert (pool["queued"], pool["running"], pool["expired_leases"]) == (0, 1, 1)

    async def test_finished_jobs_are_not_counted(self, client: AsyncClient) -> None:
        job_id = (await create_job(client))["id"]
        assert (await client.post(f"/v1/jobs/{job_id}/cancel", headers=auth_headers())).status_code == 200
        pools = (await client.get(STATUS_URL, headers=operator_headers())).json()["pools"]
        assert all((p["queued"], p["running"]) == (0, 0) for p in pools)

    async def test_lists_live_workers_and_their_pools(self, client: AsyncClient) -> None:
        worker_id = new_id()
        with begin() as conn:
            workers.register(
                conn,
                workers.NewWorker(id=worker_id, kind="media", host="node-2", version="0.1.0", pool="media,batch_gpu"),
            )
            workers.update_state(conn, worker_id, state="busy", models=["gigaam-v4-ctc"])
        data = (await client.get(STATUS_URL, headers=operator_headers())).json()
        (worker,) = [w for w in data["workers"] if w["id"] == str(worker_id)]
        assert (worker["kind"], worker["pools"], worker["state"]) == ("media", ["media", "batch_gpu"], "busy")
        assert (worker["loaded_models"], worker["installed_models"]) == (["gigaam-v4-ctc"], [])
        assert [(p["name"], p["workers"]) for p in data["pools"]] == [("media", 1), ("inference", 1), ("batch_gpu", 1)]

    async def test_stale_and_stopped_workers_are_left_out(self, client: AsyncClient) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(update(workers_table).values(heartbeat_at=datetime.now(UTC) - timedelta(hours=1)))
        data = (await client.get(STATUS_URL, headers=operator_headers())).json()
        assert data["workers"] == [] and all(p["workers"] == 0 for p in data["pools"])

    async def test_a_stopped_worker_is_left_out(self, client: AsyncClient) -> None:
        worker_id = helpers.register_inference_worker(pool="media", state="stopped")
        data = (await client.get(STATUS_URL, headers=operator_headers())).json()
        assert str(worker_id) not in [w["id"] for w in data["workers"]]
        empty = {"name": "media", "queued": 0, "running": 0, "expired_leases": 0, "workers": 0, **IDLE}
        assert data["pools"][0] == empty

    async def test_backoff_and_suspended_tenants_count_as_queued(self, client: AsyncClient, south) -> None:
        from specivo_speech.store.repos import tenants as tenant_repo
        from specivo_speech.store.tables import jobs as jobs_table

        waiting = (await create_job(client))["id"]
        await create_job(client, headers=other_headers())
        with guard.unguarded(), begin() as conn:
            conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == uuid.UUID(waiting))
                .values(run_after=datetime.now(UTC) + timedelta(hours=1))
            )
            tenant_repo.set_status(conn, south.id, "suspended")
        pools = (await client.get(STATUS_URL, headers=operator_headers())).json()["pools"]
        assert sum(p["queued"] for p in pools) == 2

    async def test_a_blob_store_that_fails_is_reported(self, client: AsyncClient, monkeypatch) -> None:
        from specivo_speech.api.v1.services import status

        async def down(*_args: object) -> None:
            raise OSError("connection refused to blobs.internal:9000")

        monkeypatch.setattr(status, "blob_io", down)
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert resp.status_code == 200
        assert resp.json()["blob_store"] == {"kind": "local", "status": "unavailable", "latency_ms": None}
        assert "blobs.internal" not in resp.text

    async def test_a_blob_store_that_times_out_is_reported(self, client: AsyncClient, monkeypatch) -> None:
        import asyncio

        from specivo_speech.api.v1.services import status

        async def slow(*_args: object) -> None:
            await asyncio.sleep(1)

        async def at_once() -> None:
            """The database's probe has the same limit, and opening a connection can take longer."""

        monkeypatch.setattr(status, "_PROBE_TIMEOUT_SECS", 0.01)
        monkeypatch.setattr(status, "ping", at_once)
        monkeypatch.setattr(status, "blob_io", slow)
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert (resp.status_code, resp.json()["blob_store"]["status"]) == (200, "unavailable")

    async def test_a_database_that_times_out_is_503(self, client: AsyncClient, monkeypatch) -> None:
        import asyncio

        from specivo_speech.api.v1.services import status

        async def slow() -> None:
            await asyncio.sleep(1)

        monkeypatch.setattr(status, "_PROBE_TIMEOUT_SECS", 0.01)
        monkeypatch.setattr(status, "ping", slow)
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert (resp.status_code, resp.json()["error"]["code"]) == (503, "not_ready")

    async def test_a_failing_status_read_is_503_without_details(self, client: AsyncClient, monkeypatch) -> None:
        from sqlalchemy.exc import OperationalError

        from specivo_speech.api.v1.services import status

        def broken(*_args: object) -> None:
            raise OperationalError("SELECT", None, Exception("connection to db.internal lost"))

        monkeypatch.setattr(status.jobs, "load_by_pool", broken)
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert (resp.status_code, resp.json()["error"]["code"]) == (503, "not_ready")
        assert "db.internal" not in resp.text

    async def test_a_database_that_fails_is_503_without_details(self, client: AsyncClient, monkeypatch) -> None:
        from specivo_speech.api.v1.services import status

        async def down() -> None:
            raise OSError("connection refused to db.internal:5432")

        monkeypatch.setattr(status, "ping", down)
        resp = await client.get(STATUS_URL, headers=operator_headers())
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "not_ready" and resp.headers["Retry-After"]
        assert "db.internal" not in resp.text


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
