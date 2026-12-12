"""Several inference pools (``INFERENCE_POOLS``) through the API, the store and the workers: the
models of each pool, pools started on demand, the hand-over, admission and the checks."""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from specivo_speech.core.ids import new_id
from specivo_speech.doctor import Status
from specivo_speech.doctor import pools as pools_check
from specivo_speech.queue import recovery
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, jobs, usage, workers
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import usage_records
from specivo_speech.store.tables import workers as workers_table
from specivo_speech.store.types import utc_after
from specivo_speech.workers.daemon import Worker
from tests import helpers, media_samples
from tests.conftest import Tenant, auth_headers, operator_headers
from tests.fake_host import FakeHost
from tests.v1 import create_job, error, transcribe, upload

# Also run on SQLite (SPEECH_TEST_DB=sqlite) and through PgBouncer.
pytestmark = [pytest.mark.both_dialects, pytest.mark.pgbouncer]

GPU_MODELS = ("whisper-large-v3", "silero-vad-v6", "wav2vec2-base-960h-en", "pyannote-community-1")
CPU_MODELS = ("whisper-small", "silero-vad-v6", "wav2vec2-base-960h-en")
DAY = 86_400
HOUR_MS = 3_600_000


@pytest.fixture
def two_pools(test_settings: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(test_settings, "inference_pools", "gpu:on_demand,cpu")
    return test_settings


def _age(worker_id: uuid.UUID, secs: float, state: str | None = None) -> None:
    """The worker was last heard from ``secs`` ago (and ended in ``state``)."""
    values: dict[str, Any] = {"heartbeat_at": utc_after(-secs)}
    if state is not None:
        values["state"] = state
    with guard.unguarded(), begin() as conn:
        conn.execute(update(workers_table).where(workers_table.c.id == worker_id).values(**values))


def _rows() -> set[uuid.UUID]:
    with guard.unguarded(), begin() as conn:
        return set(conn.execute(select(workers_table.c.id)).scalars())


def _job(tenant: Tenant, job_id: str) -> Any:
    with begin() as conn:
        return jobs.get(conn, tenant.context, uuid.UUID(job_id))


def _set_audio(job_id: str, audio_ms: int) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).where(jobs_table.c.id == uuid.UUID(job_id)).values(audio_ms=audio_ms))


def _backdate_usage() -> None:
    """The usage records are a minute old: a pace needs time between the first one and now."""
    with guard.unguarded(), begin() as conn:
        conn.execute(update(usage_records).values(at=utc_after(-60)))


async def _capabilities(client: AsyncClient) -> dict[str, Any]:
    resp = await client.get("/v1/capabilities", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestThePoolOfAJob:
    async def test_by_default_the_plan_names_inference(self, client: AsyncClient, north: Tenant) -> None:
        job = await create_job(client, language="en")
        assert job["plan"]["pool"] == "inference"
        assert _job(north, job["id"]).pool == "media"

    async def test_by_default_a_worker_of_another_pool_counts_for_nothing(self, client: AsyncClient) -> None:
        helpers.register_inference_worker(CPU_MODELS, pool="gpu")
        job = await create_job(client, language="en", tier="accurate")
        assert (job["plan"]["pool"], job["plan"]["stages"]["recognition"]["model"]) == ("inference", "whisper-large-v3")

    async def test_tier_pin_and_rule(self, client: AsyncClient, two_pools: Any, monkeypatch) -> None:
        from specivo_speech.core.routing_rules import RoutingRule

        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")

        async def chosen(**options: Any) -> tuple[str, str]:
            plan = (await create_job(client, language="en", **options))["plan"]
            return plan["pool"], plan["stages"]["recognition"]["model"]

        assert await chosen(tier="accurate") == ("gpu", "whisper-large-v3")
        assert await chosen(tier="fast") == ("cpu", "whisper-small")
        assert await chosen(tier="accurate", models={"recognition": "whisper-small"}) == ("cpu", "whisper-small")
        assert (await chosen(tier="fast", diarization={"mode": "required"}))[0] == "gpu"
        monkeypatch.setattr(two_pools, "routing_rules", (RoutingRule(language="en", use="whisper-large-v3"),))
        assert await chosen(tier="fast") == ("gpu", "whisper-large-v3")

    async def test_the_pools_are_judged_apart(self, client: AsyncClient, two_pools: Any, caplog) -> None:
        """Two workers of one pool share what both have; the other pool takes nothing away."""
        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        helpers.register_inference_worker(CPU_MODELS[:2], pool="cpu")
        with caplog.at_level(logging.WARNING):
            found = {m["id"]: m["pools"] for m in (await _capabilities(client))["models"]}
        assert found == {
            "whisper-large-v3": ["gpu"],
            "whisper-small": ["cpu"],
            "silero-vad-v6": ["gpu", "cpu"],
            "wav2vec2-base-960h-en": ["gpu"],
            "pyannote-community-1": ["gpu"],
        }
        warned = [r.getMessage() for r in caplog.records if "different models installed" in r.getMessage()]
        assert warned and all("pool cpu" in w and w.endswith("wav2vec2-base-960h-en") for w in warned)

    async def test_pins_in_different_pools(self, client: AsyncClient, two_pools: Any) -> None:
        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        file = await upload(client)
        pins = {"recognition": "whisper-small", "diarization": "pyannote-community-1"}
        resp = await transcribe(client, file["id"], language="en", models=pins, diarization={"mode": "required"})
        found = error(resp, 422)
        assert (found["code"], found["details"]["reason"]) == ("model_unavailable", "no_single_pool")


class TestAway:
    """A configured pool without the flag and without a live worker: the CPU daemon restarts."""

    @pytest.fixture
    def cpu_away(self, client: AsyncClient, two_pools: Any) -> None:
        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        _age(helpers.register_inference_worker(CPU_MODELS, pool="cpu"), 5, "stopped")

    async def test_a_model_only_it_has_is_not_ready(self, client: AsyncClient, cpu_away: None) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], language="en", models={"recognition": "whisper-small"})
        found = error(resp, 503)
        assert (found["code"], found["retryable"]) == ("not_ready", True)
        assert int(resp.headers["Retry-After"]) > 0

    async def test_what_the_other_pool_can_run_goes_there(self, client: AsyncClient, cpu_away: None) -> None:
        assert (await create_job(client, language="en", tier="fast"))["plan"]["pool"] == "gpu"

    async def test_auto_is_not_planned_in_the_one_language_of_the_other(
        self, client: AsyncClient, two_pools: Any
    ) -> None:
        helpers.register_inference_worker(["whisper-th-large-v3-combined", "silero-vad-v6"], pool="gpu")
        cpu = helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        _age(cpu, 5, "stopped")
        file = await upload(client)
        assert error(await transcribe(client, file["id"], language="auto"), 503)["code"] == "not_ready"
        _age(cpu, 0, "idle")
        assert (await transcribe(client, file["id"], language="auto")).json()["plan"]["pool"] == "cpu"

    async def test_it_is_not_shown(self, client: AsyncClient, cpu_away: None) -> None:
        caps = await _capabilities(client)
        assert "cpu" not in [p["name"] for p in caps["pools"]]
        assert "whisper-small" not in [m["id"] for m in caps["models"]]
        listed = (await client.get("/v1/models", headers=auth_headers())).json()["data"]
        assert "whisper-small" not in [m["id"] for m in listed]

    async def test_what_nobody_has_is_still_refused(self, client: AsyncClient, cpu_away: None) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], language="en", models={"recognition": "whisper-medium"})
        found = error(resp, 422)
        assert (found["code"], found["details"]["available"]) == ("model_unavailable", ["whisper-large-v3"])


class TestOnDemand:
    @pytest.mark.parametrize("state", [None, "stopped", "error"])
    async def test_a_pool_that_is_off_keeps_the_models_of_its_last_worker(
        self, client: AsyncClient, two_pools: Any, state: str | None
    ) -> None:
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        _age(helpers.register_inference_worker(CPU_MODELS, pool="gpu"), 40 * DAY, "stopped")  # an older one
        _age(helpers.register_inference_worker(GPU_MODELS, pool="gpu"), 30 * DAY, state)
        job = await create_job(client, language="en", tier="accurate")
        assert job["plan"]["pool"] == "gpu"
        caps = await _capabilities(client)
        assert {"name": "gpu", "available": "on_demand", "workers": 0} in caps["pools"]
        assert {"name": "cpu", "available": "now", "workers": 1} in caps["pools"]
        assert {m["id"]: m["pools"] for m in caps["models"]}["whisper-large-v3"] == ["gpu"]

    async def test_a_live_worker_counts_before_the_rows_of_dead_ones(self, client: AsyncClient, two_pools: Any) -> None:
        _age(helpers.register_inference_worker(GPU_MODELS, pool="gpu"), DAY)
        helpers.register_inference_worker(CPU_MODELS, pool="gpu")
        job = await create_job(client, language="en", tier="accurate")
        assert job["plan"]["stages"]["recognition"]["model"] == "whisper-small"

    async def test_one_that_never_had_a_worker_is_passed_over(self, client: AsyncClient, two_pools: Any) -> None:
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        assert (await create_job(client, language="en", tier="accurate"))["plan"]["pool"] == "cpu"
        assert "gpu" not in [p["name"] for p in (await _capabilities(client))["pools"]]

    async def test_a_pool_without_the_flag_is_passed_over_while_it_is_off(
        self, client: AsyncClient, two_pools: Any
    ) -> None:
        _age(helpers.register_inference_worker(GPU_MODELS, pool="gpu"), 30 * DAY)
        _age(helpers.register_inference_worker(CPU_MODELS, pool="cpu"), 600)
        assert (await create_job(client, language="en", tier="fast"))["plan"]["pool"] == "gpu"
        assert "cpu" not in [p["name"] for p in (await _capabilities(client))["pools"]]

    async def test_no_pool_at_all_is_not_ready(self, client: AsyncClient, two_pools: Any) -> None:
        _age(helpers.register_inference_worker(CPU_MODELS, pool="cpu"), 600)
        file = await upload(client)  # the only live worker serves `inference`, which is not configured
        assert error(await transcribe(client, file["id"], language="en"), 503)["code"] == "not_ready"

    def test_the_last_worker_of_a_pool(self, db: Any) -> None:
        _age(helpers.register_inference_worker(["whisper-small"], pool="gpu"), 20)
        _age(helpers.register_inference_worker(["whisper-base"], pool="cpu,gpu"), 10)
        helpers.register_inference_worker(["whisper-large-v3"], pool="gpu_two")
        with begin() as conn:
            assert workers.last_installed(conn, "gpu") == ["whisper-small"]  # the newest of it alone
            assert workers.last_installed(conn, "cpu") == ["whisper-base"]
            assert workers.last_installed(conn, "gpu_two") == ["whisper-large-v3"]
            assert workers.last_installed(conn, "gpuxtwo") is None  # `_` is no wildcard
            assert workers.last_installed(conn, "other") is None

    def test_a_worker_that_helped_out_does_not_stand_for_the_pool(self, db: Any) -> None:
        """The CPU worker drained the GPU's queue after the GPU machine went off."""
        rows = {}
        for pool, installed, days in (
            ("gpu", CPU_MODELS, 50),
            ("media,gpu", GPU_MODELS, 40),
            ("gpu,media", CPU_MODELS, 45),
            ("cpu,gpu", CPU_MODELS, 20),
            ("cpu,gpu_two", CPU_MODELS, 30),
        ):
            rows[pool] = helpers.register_inference_worker(installed, pool=pool)
            _age(rows[pool], days * DAY, "stopped")
        for _ in range(2):  # before and after the pruning
            with begin() as conn:
                assert workers.last_installed(conn, "gpu") == list(GPU_MODELS)
                assert workers.last_installed(conn, "cpu") == list(CPU_MODELS)  # no row of its own
            recovery.prune_worker_rows(7 * DAY)
        assert _rows() == {rows["media,gpu"], rows["cpu,gpu"], rows["cpu,gpu_two"]}

    def test_the_newest_row_of_each_inference_pool_outlives_the_pruning(self, db: Any) -> None:
        old_gpu = helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        new_gpu = helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        both = helpers.register_inference_worker(CPU_MODELS, pool="cpu,media")
        replaced = helpers.register_inference_worker(CPU_MODELS, pool="inference")
        live = helpers.register_inference_worker(CPU_MODELS, pool="inference")
        media = new_id()
        with begin() as conn:
            workers.register(
                conn, workers.NewWorker(id=media, kind="media", host="node-1", version="0.1.0", pool="media")
            )
        for worker_id, days in ((old_gpu, 90), (new_gpu, 60), (both, 30), (replaced, 20), (media, 10)):
            _age(worker_id, days * DAY, "stopped")
        assert recovery.prune_worker_rows(7 * DAY) == 3
        assert _rows() == {new_gpu, both, live}
        assert recovery.prune_worker_rows(7 * DAY) == 0


def _worker(store: Any, pools: tuple[str, ...], manager: Any = None) -> Worker:
    config = QueueConfig(
        pools=pools, heartbeat_secs=0.05, lease_secs=30, backoff_secs=60, poll_secs=0.01, shutdown_grace_secs=5
    )
    worker_id = new_id()
    with begin() as conn:
        kind = "media" if pools == ("media",) else "inference"
        workers.register(conn, workers.NewWorker(id=worker_id, kind=kind, host="node-1", version="0.1.0"))
    return Worker(worker_id=worker_id, manager=manager, blobs=store, config=config)


class TestThroughTheWorkers:
    async def test_each_worker_claims_only_the_jobs_of_its_pool(
        self, client: AsyncClient, north: Tenant, two_pools: Any, tmp_path: Path
    ) -> None:
        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        store = helpers.store_of(two_pools)
        audio = media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes()
        job_ids = {}
        for tier in ("accurate", "fast"):
            file = await upload(client, audio, part_name="t.wav")
            resp = await transcribe(client, file["id"], language="en", tier=tier)
            job_ids[tier] = (file["id"], resp.json()["id"])
        media = _worker(store, ("media",))
        assert media.round(threading.Event()) and media.round(threading.Event())
        assert _job(north, job_ids["accurate"][1]).pool == "gpu"
        assert _job(north, job_ids["fast"][1]).pool == "cpu"

        gpu, cpu = (
            _worker(store, ("gpu",), FakeHost(expect_bytes=None)),
            _worker(store, ("cpu",), FakeHost(expect_bytes=None)),
        )
        assert cpu.round(threading.Event())
        assert not cpu.round(threading.Event()), "the CPU worker leaves the GPU's job alone"
        assert _job(north, job_ids["fast"][1]).status == "succeeded"
        assert _job(north, job_ids["accurate"][1]).status == "queued"
        assert gpu.round(threading.Event())
        assert not gpu.round(threading.Event())
        assert _job(north, job_ids["accurate"][1]).status == "succeeded"

        # the recognition audio exists now: a second job starts in its inference pool
        again = await transcribe(client, job_ids["fast"][0], language="en", tier="accurate")
        assert _job(north, again.json()["id"]).pool == "gpu"

    async def test_a_second_job_of_one_upload_goes_to_its_own_pool(
        self, client: AsyncClient, north: Tenant, two_pools: Any, tmp_path: Path
    ) -> None:
        """Both wait in the media pool; the second finds the recognition audio the first made."""
        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        file = await upload(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), part_name="t.wav")
        first, second = [
            (await transcribe(client, file["id"], language="en", tier=tier)).json()["id"]
            for tier in ("fast", "accurate")
        ]
        media = _worker(helpers.store_of(two_pools), ("media",))
        assert media.round(threading.Event())
        assert (_job(north, first).pool, _job(north, second).pool) == ("cpu", "media")
        assert media.round(threading.Event())
        assert _job(north, second).pool == "gpu"

    async def test_a_plan_without_a_pool_is_handed_to_inference(
        self, client: AsyncClient, north: Tenant, two_pools: Any, tmp_path: Path
    ) -> None:
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        file = await upload(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), part_name="t.wav")
        job_id = (await transcribe(client, file["id"], language="en")).json()["id"]
        plan = dict(_job(north, job_id).plan)
        assert plan.pop("pool") == "cpu"
        with guard.unguarded(), begin() as conn:
            conn.execute(update(jobs_table).where(jobs_table.c.id == uuid.UUID(job_id)).values(plan=plan))
        assert _worker(helpers.store_of(two_pools), ("media",)).round(threading.Event())
        assert _job(north, job_id).pool == "inference"


class TestAdmission:
    async def _fill(self, client: AsyncClient, tenant: Tenant, pool: str) -> None:
        """An hour of the tenant's audio waits in ``pool``."""
        job = await create_job(client, language="en", tier="fast" if pool == "cpu" else "accurate")
        _set_audio(job["id"], HOUR_MS)
        helpers.move_to_pool(tenant.context, uuid.UUID(job["id"]), pool)

    @pytest.fixture
    def ceiling(self, client: AsyncClient, two_pools: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        monkeypatch.setattr(two_pools, "pool_max_queued_hours", 1)

    async def test_the_ceiling_counts_against_the_chosen_pool(
        self, client: AsyncClient, north: Tenant, ceiling: None
    ) -> None:
        await self._fill(client, north, "gpu")
        file = await upload(client)
        refused = error(await transcribe(client, file["id"], language="en", tier="accurate"), 429)
        assert (refused["code"], refused["details"]["quota"]) == ("queue_full", "pool_max_queued_hours")
        assert (await transcribe(client, file["id"], language="en", tier="fast")).status_code == 202

    async def test_one_call_with_the_file_is_admitted_against_the_chosen_pool_too(
        self, client: AsyncClient, north: Tenant, ceiling: None
    ) -> None:
        await self._fill(client, north, "gpu")

        async def submit(tier: str) -> Any:
            return await client.post(
                "/v1/transcriptions",
                files={
                    "options": (None, f'{{"language": "en", "tier": "{tier}"}}', "application/json"),
                    "file": ("lesson.mp3", b"spoken words", "audio/mpeg"),
                },
                headers=auth_headers(),
            )

        assert error(await submit("accurate"), 429)["code"] == "queue_full"
        assert (await submit("fast")).status_code == 202

    async def test_a_request_that_cannot_run_is_told_so_when_its_pool_is_unknown(
        self, client: AsyncClient, north: Tenant, ceiling: None
    ) -> None:
        await self._fill(client, north, "gpu")
        await self._fill(client, north, "cpu")
        file = await upload(client)
        pins = {"recognition": "gigaam-v4-ctc"}  # only the `inference` worker has it
        assert error(await transcribe(client, file["id"], language="ru", models=pins), 422)["code"] == (
            "model_unavailable"
        )

    async def test_with_one_pool_a_full_pool_comes_before_the_plan(
        self, client: AsyncClient, north: Tenant, test_settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(test_settings, "pool_max_queued_hours", 1)
        await self._fill(client, north, "inference")
        file = await upload(client)
        resp = await transcribe(client, file["id"], language="en", models={"recognition": "no-such-model"})
        assert error(resp, 429)["code"] == "queue_full"

    async def test_with_one_pool_a_refused_request_is_never_planned(
        self, client: AsyncClient, north: Tenant, test_settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from specivo_speech.api.v1.services import transcriptions

        monkeypatch.setattr(test_settings, "pool_max_queued_hours", 1)
        await self._fill(client, north, "inference")
        file = await upload(client)
        planned: list[int] = []
        real = transcriptions._plan_now
        monkeypatch.setattr(transcriptions, "_plan_now", lambda *a: planned.append(1) or real(*a))
        assert error(await transcribe(client, file["id"], language="en"), 429)["code"] == "queue_full"
        assert planned == []

    async def test_with_one_pool_its_ceiling_refuses_an_upload_before_the_body(
        self, client: AsyncClient, north: Tenant, test_settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The options are part of the body: wrong ones are not read yet."""
        monkeypatch.setattr(test_settings, "pool_max_queued_hours", 1)
        parts = {
            "options": (None, '{"no_such_option": 1}', "application/json"),
            "file": ("lesson.mp3", b"spoken words", "audio/mpeg"),
        }
        assert (await client.post("/v1/transcriptions", files=parts, headers=auth_headers())).status_code == 422
        await self._fill(client, north, "inference")
        resp = await client.post("/v1/transcriptions", files=parts, headers=auth_headers())
        assert error(resp, 429)["details"]["quota"] == "pool_max_queued_hours"

    async def test_a_request_its_own_limits_refuse_is_never_planned(
        self, client: AsyncClient, ceiling: None, two_pools: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from specivo_speech.api.v1.services import transcriptions

        monkeypatch.setattr(two_pools, "tenant_max_queued_jobs", 1)
        await create_job(client, language="en")
        file = await upload(client)
        planned: list[int] = []
        real = transcriptions._plan_now
        monkeypatch.setattr(transcriptions, "_plan_now", lambda *a: planned.append(1) or real(*a))
        resp = await transcribe(client, file["id"], language="en")
        assert error(resp, 429)["details"]["quota"] == "max_queued_jobs"
        assert planned == []

    async def test_an_accepted_request_is_planned_once(
        self, client: AsyncClient, ceiling: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from specivo_speech.api.v1.services import transcriptions

        planned: list[int] = []
        real = transcriptions._plan_now
        monkeypatch.setattr(transcriptions, "_plan_now", lambda *a: planned.append(1) or real(*a))
        await create_job(client, language="en")
        assert planned == [1]

    async def test_a_repeat_with_the_same_key_is_not_planned_again(self, client: AsyncClient, two_pools: Any) -> None:
        cpu = helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        file = await upload(client)
        headers = {**auth_headers(), "Idempotency-Key": "same"}
        first = await transcribe(client, file["id"], headers=headers, language="en")
        _age(cpu, 600)  # no pool could run it now
        again = await transcribe(client, file["id"], headers=headers, language="en")
        assert (again.status_code, again.json()["id"]) == (202, first.json()["id"])

    async def test_the_pace_of_a_pool(self, client: AsyncClient, north: Tenant, two_pools: Any) -> None:
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        ids = [uuid.UUID((await create_job(client, language="en"))["id"]) for _ in range(3)]
        for job_id, pool in zip(ids, ("gpu", "gpu", "cpu"), strict=True):
            helpers.move_to_pool(north.context, job_id, pool)
            with begin() as conn:
                usage.add(conn, north.context, Usage(kind="transcription", audio_ms=1000, job_id=job_id))
        _backdate_usage()
        with begin() as conn:
            found = {
                pool: consumption.recent_pace(conn, north.context, pool)
                for pool in ("gpu", "cpu", "inference", "media", None)
            }
        # the first one only starts the clock
        assert {pool: pace and pace.jobs for pool, pace in found.items()} == {
            "gpu": 1, "cpu": None, "inference": None, "media": None, None: 2
        }  # fmt: skip

    def test_the_pace_counts_the_records_of_deleted_jobs_in_every_inference_pool(self, north: Tenant) -> None:
        for _ in range(3):
            with begin() as conn:
                usage.add(conn, north.context, Usage(kind="transcription", audio_ms=1000, job_id=new_id()))
        _backdate_usage()
        with begin() as conn:
            gpu, media = (consumption.recent_pace(conn, north.context, pool) for pool in ("gpu", "media"))
        assert gpu is not None and gpu.jobs == 2
        assert media is None


class TestViews:
    async def test_the_operator_sees_every_configured_pool(self, client: AsyncClient, two_pools: Any) -> None:
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        status = (await client.get("/v1/admin/status", headers=operator_headers())).json()
        assert [(p["name"], p["workers"]) for p in status["pools"]] == [
            ("media", 0), ("inference", 1), ("cpu", 1), ("gpu", 0)
        ]  # fmt: skip

    def test_the_gauges_of_a_configured_pool_start_at_0(self, db: Any) -> None:
        from specivo_speech.core.metrics import REGISTRY
        from specivo_speech.housekeeper.gauges import QueueGauges

        assert QueueGauges(["idle_pool"]).refresh()
        assert REGISTRY.get_sample_value("speech_jobs_queued", {"pool": "idle_pool"}) == 0


class TestDoctor:
    def _check(self, settings: Any) -> Any:
        with begin() as conn:
            return pools_check.check(conn, settings.planned_pools())

    def test_each_pool_has_a_worker(self, db: Any, two_pools: Any) -> None:
        helpers.register_inference_worker(GPU_MODELS, pool="gpu,media")
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        assert self._check(two_pools).status is Status.PASS

    def test_a_pool_on_demand_may_be_off_once_its_models_are_known(self, db: Any, two_pools: Any) -> None:
        helpers.register_inference_worker(CPU_MODELS, pool="cpu")
        never = self._check(two_pools)
        assert never.status is Status.WARN and "gpu: never had a worker" in never.detail
        _age(helpers.register_inference_worker(GPU_MODELS, pool="gpu"), 30 * DAY, "stopped")
        known = self._check(two_pools)
        assert known.status is Status.PASS and f"last worker had {len(GPU_MODELS)} models" in known.detail

    def test_a_pool_without_a_worker_and_a_worker_without_a_pool(self, db: Any, two_pools: Any) -> None:
        helpers.register_inference_worker(GPU_MODELS, pool="gpu")
        helpers.register_inference_worker(CPU_MODELS, pool="inference")
        found = self._check(two_pools)
        assert found.status is Status.WARN
        assert "cpu: no live worker" in found.detail and "cpu:on_demand" in found.detail
        assert "workers claim from inference, which INFERENCE_POOLS does not name" in found.detail

    @pytest.mark.parametrize(
        ("pools", "status", "says"),
        [
            ((), Status.PASS, "no inference worker is running now"),
            (("inference",), Status.PASS, "inference: 1 live"),
            (("gpu",), Status.WARN, "workers claim from gpu"),
        ],
    )
    def test_the_default(self, db: Any, test_settings: Any, pools: Sequence[str], status: Status, says: str) -> None:
        for pool in pools:
            helpers.register_inference_worker(pool=pool)
        found = self._check(test_settings)
        assert found.status is status and says in found.detail

    def test_one_pool_that_is_not_the_default_needs_a_worker(self, db: Any, test_settings: Any, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "inference_pools", "gpu")
        assert self._check(test_settings).status is Status.WARN
