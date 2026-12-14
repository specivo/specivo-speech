"""Quotas and admission control: queue limits, daily and monthly audio, storage, the
recognize allowance, ``GET /v1/quotas``, ``GET /v1/usage`` and the quota names."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from specivo_speech.core import quotas
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, tenants, usage
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import usage_records
from tests import helpers
from tests.conftest import Tenant, auth_headers, other_headers
from tests.v1 import CONTENT, create_job, error, field_codes, transcribe, upload

# Also run on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = pytest.mark.both_dialects

HOUR_MS = 3_600_000


def _quota(tenant: Tenant, name: str, value: Any) -> None:
    with begin() as conn:
        assert tenants.set_quota(conn, tenant.id, name, value)


def _usage(tenant: Tenant, kind: str, audio_ms: int, model_id: str | None = None, compute_ms: int = 0) -> None:
    with begin(tenant.context) as conn:
        usage.add(conn, tenant.context, Usage(kind=kind, audio_ms=audio_ms, model_id=model_id, compute_ms=compute_ms))


def _backdate_usage(days: int) -> None:
    from specivo_speech.store.types import utc_after

    with guard.unguarded(), begin() as conn:
        conn.execute(update(usage_records).values(at=utc_after(-days * 86400)))


def _set_audio(job_id: str, audio_ms: int) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).where(jobs_table.c.id == uuid.UUID(job_id)).values(audio_ms=audio_ms))


class TestQuotaNames:
    @pytest.mark.parametrize(
        ("name", "text", "expected"),
        [
            ("max_queued_jobs", "200", 200),
            ("audio_hours_per_day", "1.5", 1.5),
            ("storage_gb", " 0 ", 0.0),
            ("max_priority", "9", 9),
            ("storage_gb", "default", None),
        ],
    )
    def test_parse(self, name: str, text: str, expected) -> None:
        assert quotas.parse(name, text) == expected

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("max_queued_jobs", "1.5"),
            ("max_queued_jobs", "-1"),
            ("audio_hours_per_day", "nan"),
            ("audio_hours_per_day", "1e12"),
            ("max_priority", "10"),
            ("no_such_quota", "1"),
        ],
    )
    def test_parse_refuses(self, name: str, text: str) -> None:
        with pytest.raises(ValueError):
            quotas.parse(name, text)

    def test_own_value_wins_and_malformed_ones_count_as_unset(self, test_settings) -> None:
        assert quotas.limit({"max_queued_jobs": 5}, "max_queued_jobs", test_settings) == 5
        assert quotas.limit({}, "max_queued_jobs", test_settings) == test_settings.tenant_max_queued_jobs
        assert quotas.limit({"max_queued_jobs": "5"}, "max_queued_jobs", test_settings) == 1000
        assert quotas.limit({"max_queued_jobs": True}, "max_queued_jobs", test_settings) == 1000
        assert quotas.limit(None, "max_running_jobs", object()) == 0  # a default the settings lack: none


class TestQueueLimits:
    async def test_one_job_past_the_tenants_queue_is_429_queue_full(self, client: AsyncClient, north) -> None:
        _quota(north, "max_queued_jobs", 1)
        file = await upload(client)
        assert (await transcribe(client, file["id"])).status_code == 202
        resp = await transcribe(client, file["id"])
        found = error(resp, 429)
        assert found["code"] == "queue_full" and found["retryable"] is True
        assert found["details"] == {"quota": "max_queued_jobs", "limit": 1, "used": 1, "unit": "jobs"}
        assert resp.headers["Retry-After"] == "60"

    async def test_other_tenants_are_not_held_back(self, client: AsyncClient, north) -> None:
        _quota(north, "max_queued_jobs", 1)
        await create_job(client)
        assert (await transcribe(client, (await upload(client))["id"])).status_code == 429
        await create_job(client, headers=other_headers())

    async def test_a_cancelled_job_frees_its_place(self, client: AsyncClient, north) -> None:
        _quota(north, "max_queued_jobs", 1)
        job = await create_job(client)
        await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
        await create_job(client)

    async def test_the_default_comes_from_the_settings(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "tenant_max_queued_jobs", 1)
        monkeypatch.setattr(test_settings, "queue_full_retry_after_secs", 7)
        await create_job(client)
        resp = await transcribe(client, (await upload(client))["id"])
        assert error(resp, 429)["code"] == "queue_full" and resp.headers["Retry-After"] == "7"

    async def test_queued_audio_hours(self, client: AsyncClient, north) -> None:
        _quota(north, "max_queued_audio_hours", 1)
        job = await create_job(client)
        _set_audio(job["id"], HOUR_MS)  # the probe found an hour
        found = error(await transcribe(client, (await upload(client))["id"]), 429)
        assert found["details"]["quota"] == "max_queued_audio_hours"

    async def test_the_pool_ceiling_counts_every_tenant(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "pool_max_queued_hours", 1)
        _set_audio((await create_job(client, headers=other_headers()))["id"], HOUR_MS // 2)
        _set_audio((await create_job(client))["id"], HOUR_MS // 2)  # each has its share: half of it
        found = error(await transcribe(client, (await upload(client))["id"]), 429)
        assert (found["code"], found["details"]["quota"]) == ("queue_full", "pool_max_queued_hours")
        assert "used" not in found["details"]  # other tenants' queue stays private

    async def test_conversions_and_edits_are_admitted_too(self, client: AsyncClient, north) -> None:
        _quota(north, "max_queued_jobs", 1)
        await create_job(client)
        body = {"file_id": (await upload(client))["id"], "preset": "playback"}
        resp = await client.post("/v1/conversions", json=body, headers=auth_headers())
        assert error(resp, 429)["code"] == "queue_full"
        edit = {"file_id": body["file_id"], "operations": [{"action": "cut", "start_ms": 0, "end_ms": 10}]}
        assert error(await client.post("/v1/edits", json=edit, headers=auth_headers()), 429)["code"] == "queue_full"


class TestAudioQuotas:
    async def test_the_daily_audio_quota(self, client: AsyncClient, north) -> None:
        _quota(north, "audio_hours_per_day", 1)
        _usage(north, "transcription", HOUR_MS)
        resp = await transcribe(client, (await upload(client))["id"])
        found = error(resp, 429)
        assert found["code"] == "quota_exceeded"
        assert found["details"] == {"quota": "audio_hours_per_day", "limit": 1, "used": 1.0, "unit": "hours"}
        assert 1 <= int(resp.headers["Retry-After"]) <= 86400  # until the next UTC day

    async def test_open_jobs_count_against_it(self, client: AsyncClient, north) -> None:
        _quota(north, "audio_hours_per_month", 1)
        job = await create_job(client)
        _set_audio(job["id"], HOUR_MS)
        assert error(await transcribe(client, (await upload(client))["id"]), 429)["code"] == "quota_exceeded"

    async def test_recognize_usage_does_not_count_as_batch(self, client: AsyncClient, north) -> None:
        _quota(north, "audio_hours_per_day", 1)
        _usage(north, "recognize", 2 * HOUR_MS)
        await create_job(client)

    async def test_yesterdays_usage_is_not_todays(self, client: AsyncClient, north) -> None:
        _quota(north, "audio_hours_per_day", 1)
        _usage(north, "transcription", HOUR_MS)
        _backdate_usage(days=2)
        await create_job(client)

    async def test_the_size_estimate_before_the_probe(
        self, client: AsyncClient, north, test_settings, monkeypatch
    ) -> None:
        # 8 kbit/s: 1000 bytes a second; 2 MB counts as 2000 seconds until probed.
        monkeypatch.setattr(test_settings, "admission_audio_kbps", 8)
        _quota(north, "audio_hours_per_day", 1)
        first = await upload(client, content=b"x" * 2_000_000)
        assert (await transcribe(client, first["id"])).status_code == 202
        found = error(await transcribe(client, first["id"]), 429)  # 4000 s with the open job
        assert found["details"]["quota"] == "audio_hours_per_day"
        await create_job(client)  # a small one still fits

    async def test_a_job_larger_than_the_quota_by_itself_is_413(
        self, client: AsyncClient, north, test_settings, monkeypatch
    ) -> None:
        monkeypatch.setattr(test_settings, "admission_audio_kbps", 8)
        _quota(north, "audio_hours_per_day", 1)
        big = await upload(client, content=b"x" * 4_000_000)
        resp = await transcribe(client, big["id"])
        found = error(resp, 413)
        assert found["code"] == "too_large" and found["retryable"] is False
        assert found["details"]["quota"] == "audio_hours_per_day"
        assert "Retry-After" not in resp.headers

    async def test_a_typical_recording_fits_its_real_length(self, client: AsyncClient, north) -> None:
        # 7 minutes at 128 kbit/s (6.7 MB) against one hour a day.
        _quota(north, "audio_hours_per_day", 1)
        rec = await upload(client, content=b"x" * 6_720_000)
        assert (await transcribe(client, rec["id"])).status_code == 202

    @pytest.mark.parametrize(
        ("media", "size", "expected"),
        [
            (None, 16_000 * 60, 60_000),  # 128 kbit/s: 16000 bytes a second
            ({"duration_ms": 1234}, 16_000 * 60, 1234),
            # A container whose header only estimates: what is stored was measured.
            ({"duration_ms": 1234, "container": "mp3"}, 16_000 * 60, 1234),
            ({"duration_ms": 1234, "has_video": True}, 16_000 * 60, 1234),
            ({"duration_ms": None, "container": "mp3"}, 16_000 * 60, 60_000),
            ({"duration_ms": True}, 16_000 * 60, 60_000),
            (None, None, None),
        ],
    )
    def test_the_estimate(self, test_settings, media, size, expected) -> None:
        from types import SimpleNamespace

        from specivo_speech.api.v1.services.admission import estimated_audio_ms

        row: Any = SimpleNamespace(media=media, bytes=size)
        assert estimated_audio_ms(row, test_settings) == expected

    def test_the_estimate_is_capped(self, test_settings) -> None:
        from types import SimpleNamespace

        from specivo_speech.api.v1.services.admission import estimated_audio_ms

        row: Any = SimpleNamespace(media=None, bytes=10**15)
        assert estimated_audio_ms(row, test_settings) == test_settings.media_max_duration_secs * 1000


class TestStorage:
    async def test_an_upload_past_the_quota_is_413(self, client: AsyncClient, north) -> None:
        _quota(north, "storage_gb", 0.00002)  # 20 kB
        await upload(client, content=b"x" * 15_000)
        resp = await client.post(
            "/v1/files", files={"file": ("a.mp3", b"x" * 10_000, "audio/mpeg")}, headers=auth_headers()
        )
        found = error(resp, 413)
        assert found["code"] == "too_large"
        assert found["details"]["quota"] == "storage_gb" and found["details"]["unit"] == "gb"

    async def test_a_full_tenant_is_refused_before_the_upload(self, client: AsyncClient, north) -> None:
        _quota(north, "storage_gb", 0.00001)
        await upload(client, content=b"x" * 10_000)
        resp = await client.post("/v1/files", files={"file": ("a.mp3", b"x", "audio/mpeg")}, headers=auth_headers())
        assert error(resp, 413)["details"]["quota"] == "storage_gb"

    async def test_a_deleted_file_frees_its_room(self, client: AsyncClient, north) -> None:
        _quota(north, "storage_gb", 0.00002)
        file = await upload(client, content=b"x" * 15_000)
        assert (await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())).status_code in (200, 204)
        await upload(client, content=b"x" * 15_000)

    async def test_the_multipart_transcription_checks_it(self, client: AsyncClient, north) -> None:
        _quota(north, "storage_gb", 0.00001)
        await upload(client, content=b"x" * 10_000)
        resp = await client.post(
            "/v1/transcriptions", files={"file": ("a.mp3", CONTENT, "audio/mpeg")}, headers=auth_headers()
        )
        assert error(resp, 413)["details"]["quota"] == "storage_gb"

    async def test_a_conversion_is_refused_at_the_quota(self, client: AsyncClient, north) -> None:
        _quota(north, "storage_gb", 0.00001)
        file = await upload(client, content=b"x" * 10_000)
        body = {"file_id": file["id"], "preset": "playback"}
        resp = await client.post("/v1/conversions", json=body, headers=auth_headers())
        assert error(resp, 413)["details"]["quota"] == "storage_gb"

    async def test_recognition_copies_do_not_count(self, client: AsyncClient, north, test_settings) -> None:
        file = await upload(client, content=b"x" * 1000)
        helpers.add_recognition_copy(helpers.store_of(test_settings), north.context, uuid.UUID(file["id"]), b"y" * 5000)
        with begin(north.context) as conn:
            assert consumption.storage(conn, north.context).total == 1000


class TestRetry:
    async def test_a_retry_is_admitted_again(self, client: AsyncClient, north) -> None:
        job = await create_job(client)
        helpers.fail(helpers.claim())
        _quota(north, "max_queued_jobs", 1)
        await create_job(client)  # the queue is full now
        resp = await client.post(f"/v1/jobs/{job['id']}/retry", headers=auth_headers())
        assert error(resp, 429)["code"] == "queue_full"
        _quota(north, "max_queued_jobs", 2)
        assert (await client.post(f"/v1/jobs/{job['id']}/retry", headers=auth_headers())).status_code == 200


class TestReplays:
    async def test_a_replay_is_never_refused_by_admission(self, client: AsyncClient, north) -> None:
        file = await upload(client)
        headers = {**auth_headers(), "Idempotency-Key": "job-1"}
        first = await client.post("/v1/transcriptions", json={"file_id": file["id"]}, headers=headers)
        assert first.status_code == 202
        _quota(north, "max_queued_jobs", 1)
        again = await client.post("/v1/transcriptions", json={"file_id": file["id"]}, headers=headers)
        assert again.status_code == 202 and again.headers["idempotency-replayed"] == "true"

    async def test_an_upload_replay_at_the_storage_quota(self, client: AsyncClient, north) -> None:
        headers = {**auth_headers(), "Idempotency-Key": "file-1"}
        files_part = {"file": ("a.mp3", b"x" * 10_000, "audio/mpeg")}
        assert (await client.post("/v1/files", files=files_part, headers=headers)).status_code == 201
        _quota(north, "storage_gb", 0.00001)
        again = await client.post("/v1/files", files=files_part, headers=headers)
        assert again.status_code == 201 and again.headers["idempotency-replayed"] == "true"


class TestPeriods:
    @pytest.mark.parametrize(
        ("at", "period", "expected"),
        [
            ("2026-12-05T10:00:00+00:00", "day", "2026-12-06T00:00:00+00:00"),
            ("2026-12-31T23:59:59+00:00", "day", "2027-01-01T00:00:00+00:00"),
            ("2027-01-31T05:00:00+00:00", "month", "2027-02-01T00:00:00+00:00"),
            ("2026-12-15T00:00:00+00:00", "month", "2027-01-01T00:00:00+00:00"),
            ("2027-01-01T06:00:00+07:00", "month", "2027-01-01T00:00:00+00:00"),  # Asia/Bangkok: still December in UTC
        ],
    )
    def test_the_next_utc_period(self, at: str, period, expected: str) -> None:
        from datetime import datetime

        from specivo_speech.store.repos import clock

        assert clock._next_period_start(datetime.fromisoformat(at), period) == datetime.fromisoformat(expected)


class TestQuotasEndpoint:
    async def test_limits_and_what_is_used(self, client: AsyncClient, north) -> None:
        _quota(north, "audio_hours_per_day", 2)
        _quota(north, "max_priority", 7)
        _usage(north, "transcription", HOUR_MS // 2)
        _usage(north, "recognize", 30_000)
        job = await create_job(client)
        _set_audio(job["id"], HOUR_MS // 4)
        resp = await client.get("/v1/quotas", headers=auth_headers())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["limits"]["audio_hours_per_day"] == 2
        assert body["limits"]["max_priority"] == 7
        assert body["limits"]["max_queued_jobs"] == 1000
        assert body["limits"]["storage_gb"] is None
        used = body["used"]
        assert used["queued_jobs"] == 1 and used["queued_audio_hours"] == 0.25
        assert used["audio_hours_today"] == 0.75 and used["audio_hours_this_month"] == 0.75
        assert used["recognize_seconds_today"] == 30.0
        assert used["storage_gb"] == round(len(CONTENT) / 10**9, 3)

    async def test_another_tenant_sees_its_own(self, client: AsyncClient, north) -> None:
        _quota(north, "max_queued_jobs", 3)
        await create_job(client)
        body = (await client.get("/v1/quotas", headers=other_headers())).json()
        assert body["limits"]["max_queued_jobs"] == 1000 and body["used"]["queued_jobs"] == 0


class TestUsage:
    async def test_the_sums_match_the_jobs_that_ran(self, client: AsyncClient, north, test_settings) -> None:
        store = helpers.store_of(test_settings)
        for _ in range(3):
            await create_job(client)
        for _ in range(3):
            helpers.succeed(helpers.claim(), store)
        await create_job(client)
        helpers.fail(helpers.claim(), retryable=False)  # a failed job writes no usage
        resp = await client.get("/v1/usage", params={"group_by": "kind,model"}, headers=auth_headers())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["group_by"] == ["kind", "model"]
        rows = body["data"]
        assert len(rows) == 1
        row = rows[0]
        assert (row["kind"], row["model_id"], row["records"]) == ("transcription", "whisper-large-v3", 3)
        assert row["audio_ms"] == 3 * 12500 and row["compute_ms"] == 3 * 1250
        assert row["period_start"] is None

    async def test_grouped_by_day(self, client: AsyncClient, north) -> None:
        _usage(north, "transcription", 1000, "whisper-large-v3")
        _backdate_usage(days=3)
        _usage(north, "transcription", 2000, "whisper-large-v3")
        _usage(north, "recognize", 500, "gigaam-v3-ctc")
        now = helpers.db_now()
        start = (now.replace(hour=0, minute=0, second=0, microsecond=0)).isoformat()
        params = {"group_by": "day", "from": start}
        days = (await client.get("/v1/usage", params=params, headers=auth_headers())).json()["data"]
        assert [(d["records"], d["audio_ms"]) for d in days] == [(2, 2500)]
        assert days[0]["kind"] is None and days[0]["period_start"].startswith(now.strftime("%Y-%m-%d"))

    async def test_other_tenants_usage_is_never_shown(self, client: AsyncClient, north, south) -> None:
        _usage(south, "transcription", 1000)
        assert (await client.get("/v1/usage", headers=auth_headers())).json()["data"] == []

    @pytest.mark.parametrize(
        ("params", "field"),
        [
            ({"group_by": "week"}, "group_by"),
            ({"from": "2026-12-05T00:00:00+00:00", "to": "2026-12-04T00:00:00+00:00"}, "from"),
            ({"from": "2025-01-01T00:00:00+00:00", "to": "2026-12-04T00:00:00+00:00"}, "to"),
            ({"from": "2026-12-01T00:00:00"}, "from"),  # no offset
        ],
    )
    async def test_bad_queries(self, client: AsyncClient, params: dict[str, str], field: str) -> None:
        found = field_codes(await client.get("/v1/usage", params=params, headers=auth_headers()))
        assert [f[1] for f in found] == [field]


class TestConsumptionRepo:
    def test_open_jobs_and_estimates(self, north: Tenant) -> None:
        from specivo_speech.core.ids import new_id
        from specivo_speech.store.repos import jobs

        with begin() as conn:
            jobs.create(
                conn,
                north.context,
                jobs.NewJob(id=new_id(), request={}, pool="inference", audio_ms=1000, trace_parent=None),
            )
            jobs.create(conn, north.context, jobs.NewJob(id=new_id(), request={}, pool="inference", trace_parent=None))
        helpers.claim()
        with begin(north.context) as conn:
            found = consumption.open_jobs(conn, north.context)
            assert found.queued_jobs == 1
            assert found.open_audio_ms == 1000
            assert found.queued_audio_ms == 0  # the queued one is not probed yet
            queue = consumption.pool_queue(conn, "inference", north.id)
            assert (queue.audio_ms, queue.own_jobs, queue.other_tenants) == (0, 1, 0)
