"""Admission: the storage a job reserves, the fair share of the pool ceiling and
``Retry-After`` of ``queue_full``, also with requests at the same moment."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update

from specivo_speech.core.ids import new_id
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, files, jobs, tenants, usage
from specivo_speech.store.tables import files as files_table
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import usage_records
from specivo_speech.store.types import utc_after
from tests import helpers
from tests.conftest import Tenant, auth_headers, make_tenant, other_headers
from tests.test_audio_header import flac, wav
from tests.v1 import create_job, error, transcribe, upload

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

HOUR_MS = 3_600_000
GB = 1_000_000_000
PLAYBACK_HOUR = 18_000_000 + 16 * 1024  # what an hour of the playback preset reserves


def _quota(tenant: Tenant, name: str, value: Any) -> None:
    with begin() as conn:
        assert tenants.set_quota(conn, tenant.id, name, value)


async def _hour(client: AsyncClient) -> str:
    """An uploaded file probed as one hour of 48 kHz stereo (compressed: its few bytes say
    nothing about its archive)."""
    file_id = (await upload(client))["id"]
    stream = {"index": 0, "codec": "opus", "sample_rate": 48_000, "channels": 2, "duration_ms": HOUR_MS}
    media = {"container": "ogg", "duration_ms": HOUR_MS, "stream_count": 1, "has_video": False}
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(files_table)
            .where(files_table.c.id == uuid.UUID(file_id))
            .values(media={**media, "audio_streams": [stream]})
        )
    return file_id


async def _convert(client: AsyncClient, file_id: str, **options: Any) -> Response:
    body = {"file_id": file_id, "preset": "playback", **options}
    return await client.post("/v1/conversions", json=body, headers=auth_headers())


def _reserved(tenant: Tenant) -> int:
    """What the tenant's storage holds beyond its files."""
    with guard.unguarded(), begin() as conn:
        sizes = conn.execute(select(files_table.c.bytes).where(files_table.c.status != "deleted")).scalars()
        stored = sum(size or 0 for size in sizes)
    with begin() as conn:
        return consumption.storage(conn, tenant.context).total - stored


class TestStorageReservation:
    async def test_jobs_together_cannot_pass_the_quota(self, client: AsyncClient, north: Tenant) -> None:
        file_id = await _hour(client)
        _quota(north, "storage_gb", 2.5 * PLAYBACK_HOUR / GB)
        assert (await _convert(client, file_id)).status_code == 202
        assert (await _convert(client, file_id)).status_code == 202
        found = error(await _convert(client, file_id), 413)
        assert (found["code"], found["details"]["quota"]) == ("too_large", "storage_gb")
        assert found["details"]["used"] == round((2 * PLAYBACK_HOUR) / GB, 3)
        edit = {"file_id": file_id, "operations": [{"action": "cut", "start_ms": 0, "end_ms": 1000}]}
        refused = await client.post("/v1/edits", json=edit, headers=auth_headers())
        assert error(refused, 413)["details"]["quota"] == "storage_gb"
        assert _reserved(north) == 2 * PLAYBACK_HOUR
        used = (await client.get("/v1/quotas", headers=auth_headers())).json()["used"]
        assert used["storage_gb"] == round(2 * PLAYBACK_HOUR / GB, 3)

    async def test_requests_at_the_same_moment(self, client: AsyncClient, north: Tenant) -> None:
        file_id = await _hour(client)
        _quota(north, "storage_gb", 3.5 * PLAYBACK_HOUR / GB)
        answers = await asyncio.gather(*(_convert(client, file_id) for _ in range(8)))
        assert sorted(a.status_code for a in answers) == [202] * 3 + [413] * 5
        assert _reserved(north) == 3 * PLAYBACK_HOUR

    async def test_an_upload_counts_what_jobs_reserve(self, client: AsyncClient, north: Tenant) -> None:
        file_id = await _hour(client)
        _quota(north, "storage_gb", (PLAYBACK_HOUR + 10_000) / GB)
        assert (await _convert(client, file_id)).status_code == 202
        part = {"file": ("a.mp3", b"x" * 20_000, "audio/mpeg")}
        assert (await client.post("/v1/files", files=part, headers=auth_headers())).status_code == 413

    async def test_every_end_of_a_job_releases_it(self, client: AsyncClient, north: Tenant) -> None:
        file_id = await _hour(client)
        cancelled = (await _convert(client, file_id)).json()["id"]
        assert _reserved(north) == PLAYBACK_HOUR
        await client.post(f"/v1/jobs/{cancelled}/cancel", headers=auth_headers())
        assert _reserved(north) == 0
        failed = (await _convert(client, file_id)).json()["id"]
        job = helpers.claim()
        assert _reserved(north) == PLAYBACK_HOUR  # running: still reserved
        helpers.fail(job)
        assert str(job.id) == failed and _reserved(north) == 0
        assert (await client.delete(f"/v1/jobs/{failed}", headers=auth_headers())).status_code == 204
        assert _reserved(north) == 0

    async def test_the_real_size_takes_its_place(self, client: AsyncClient, north: Tenant) -> None:
        """An output larger than estimated is kept and counts in full; the next job waits."""
        file_id = await _hour(client)
        _quota(north, "storage_gb", 2 * PLAYBACK_HOUR / GB)
        assert (await _convert(client, file_id)).status_code == 202
        job = helpers.claim()
        with begin(north.context) as conn:
            assert jobs.succeed(conn, north.context, job.id, worker_id=helpers.WORKER, result={})
            output = files.NewDerivedFile(
                id=new_id(),
                derived_from_id=uuid.UUID(file_id),
                role="converted",
                blob_key="k/out",
                size=3 * PLAYBACK_HOUR,
                sha256="0" * 64,
            )
            files.create_derived(conn, north.context, output)
        with begin() as conn:
            assert consumption.storage(conn, north.context).total > 3 * PLAYBACK_HOUR
        assert _reserved(north) == 0
        assert error(await _convert(client, file_id), 413)["details"]["quota"] == "storage_gb"

    async def test_a_retry_reserves_again_or_is_refused(self, client: AsyncClient, north: Tenant) -> None:
        file_id = await _hour(client)
        job_id = (await _convert(client, file_id)).json()["id"]
        helpers.fail(helpers.claim())
        _quota(north, "storage_gb", 1.5 * PLAYBACK_HOUR / GB)
        assert (await _convert(client, file_id)).status_code == 202
        refused = await client.post(f"/v1/jobs/{job_id}/retry", headers=auth_headers())
        assert error(refused, 413)["details"]["quota"] == "storage_gb"
        _quota(north, "storage_gb", 2.5 * PLAYBACK_HOUR / GB)
        assert (await client.post(f"/v1/jobs/{job_id}/retry", headers=auth_headers())).status_code == 200
        assert _reserved(north) == 2 * PLAYBACK_HOUR

    async def test_a_transcription_reserves_nothing(self, client: AsyncClient, north: Tenant) -> None:
        await create_job(client)
        assert _reserved(north) == 0

    async def test_the_refusal_says_whether_waiting_helps(self, client: AsyncClient, north: Tenant) -> None:
        file_id = await _hour(client)
        _quota(north, "storage_gb", 1.5 * PLAYBACK_HOUR / GB)
        assert (await _convert(client, file_id)).status_code == 202
        waits = error(await _convert(client, file_id), 413)  # only the open job's reservation is in the way
        assert waits["retryable"] is True and "when those jobs have ended" in waits["message"]
        full = error(await _convert(client, file_id, channels="keep"), 413)  # twice the size: more than there is
        assert full["retryable"] is False and "delete files" in full["message"]

    @pytest.mark.parametrize("stored", ["null", "wrong"])
    async def test_a_retry_estimates_again(self, client: AsyncClient, north: Tenant, stored: str) -> None:
        """Also for a job of a version that stored no reservation."""
        job_id = (await _convert(client, await _hour(client))).json()["id"]
        helpers.fail(helpers.claim())
        with guard.unguarded(), begin() as conn:
            value = None if stored == "null" else 7
            conn.execute(update(jobs_table).where(jobs_table.c.id == uuid.UUID(job_id)).values(reserved_bytes=value))
        assert (await client.post(f"/v1/jobs/{job_id}/retry", headers=auth_headers())).status_code == 200
        assert _reserved(north) == PLAYBACK_HOUR


class TestUnprobedFiles:
    """Nobody probed the file: only a media worker does, and it needs a job to get there."""

    async def _upload(self, client: AsyncClient, content: bytes, says: int) -> tuple[str, bytes]:
        """A file that counts as ``says`` bytes without sending them."""
        file_id = (await upload(client, content=content))["id"]
        with guard.unguarded(), begin() as conn:
            conn.execute(update(files_table).where(files_table.c.id == uuid.UUID(file_id)).values(bytes=says))
        return file_id, content

    async def test_an_hour_of_wav_is_sized_by_its_header(self, client: AsyncClient, north: Tenant) -> None:
        """691 MB of 48 kHz stereo: an archive takes about as much, whatever the content type
        the client sent (``upload`` says MP3)."""
        size = 192_000 * 3600
        file_id, _ = await self._upload(client, wav() + bytes(1000), size)
        _quota(north, "storage_gb", 2)
        resp = await _convert(client, file_id, preset="archive")
        assert resp.status_code == 202, resp.text
        assert _reserved(north) == size + 16 * 1024
        assert resp.json()["input_file_id"] == file_id
        with begin(north.context) as conn:
            job = jobs.get(conn, north.context, uuid.UUID(resp.json()["id"]))
        assert job is not None and job.audio_ms == HOUR_MS
        assert (await _convert(client, file_id)).status_code == 202  # playback fits beside it

    async def test_a_flac_archive_takes_about_its_own_size(self, client: AsyncClient, north: Tenant) -> None:
        file_id, _ = await self._upload(client, flac(48_000 * 3600) + bytes(1000), 300_000_000)
        assert (await _convert(client, file_id, preset="archive")).status_code == 202
        assert _reserved(north) == pytest.approx(345_000_000, abs=50_000)

    async def test_an_edit_and_a_retry_read_the_header_too(self, client: AsyncClient, north: Tenant) -> None:
        size = 192_000 * 3600
        file_id, _ = await self._upload(client, wav() + bytes(1000), size)
        edit = {"file_id": file_id, "operations": [{"action": "cut", "start_ms": 0, "end_ms": 1000}]}
        assert (await client.post("/v1/edits", json=edit, headers=auth_headers())).status_code == 202
        assert _reserved(north) == size + 16 * 1024
        job = helpers.claim()
        helpers.fail(job)
        assert (await client.post(f"/v1/jobs/{job.id}/retry", headers=auth_headers())).status_code == 200
        assert _reserved(north) == size + 16 * 1024

    async def test_a_guess_takes_what_is_left_and_refuses_only_when_nothing_is(
        self, client: AsyncClient, north: Tenant
    ) -> None:
        """An MP3 of 100 MB: its archive is guessed far above the quota."""
        file_id, _ = await self._upload(client, b"ID3" + bytes(1000), 100_000_000)
        _quota(north, "storage_gb", 0.3)
        assert (await _convert(client, file_id, preset="archive")).status_code == 202
        assert _reserved(north) == 200_000_000
        found = error(await _convert(client, file_id, preset="archive"), 413)
        assert found["retryable"] is False and found["details"]["quota"] == "storage_gb"
        waits = error(await _convert(client, file_id), 413)
        assert waits["retryable"] is True

    async def test_content_that_cannot_be_read_is_a_guess(
        self, client: AsyncClient, north: Tenant, test_settings, caplog
    ) -> None:
        file_id, _ = await self._upload(client, wav() + bytes(1000), 1_000_000)
        store = helpers.store_of(test_settings).for_tenant(north.context)
        with begin(north.context) as conn:
            file = files.get(conn, north.context, uuid.UUID(file_id))
        assert file is not None and file.blob_key
        store.delete(file.blob_key)
        assert (await _convert(client, file_id)).status_code == 202
        assert "was not read" in caplog.text


class TestPoolShare:
    """``POOL_MAX_QUEUED_HOURS`` of 10 hours; every job is one hour."""

    @pytest.fixture(autouse=True)
    def _ceiling(self, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "pool_max_queued_hours", 10)

    @staticmethod
    def _queue(tenant: Tenant, hours: int, pool: str = "media") -> None:
        with begin(tenant.context) as conn:
            for _ in range(hours):
                new = jobs.NewJob(id=new_id(), request={}, pool=pool, audio_ms=HOUR_MS, trace_parent=None)
                jobs.create(conn, tenant.context, new)

    async def test_one_tenant_may_use_the_whole_ceiling(self, client: AsyncClient, north: Tenant) -> None:
        file_id = await _hour(client)
        self._queue(north, 9)
        assert (await transcribe(client, file_id)).status_code == 202
        found = error(await transcribe(client, file_id), 429)
        assert (found["code"], found["details"]) == (
            "queue_full",
            {"quota": "pool_max_queued_hours", "limit": 10, "unit": "hours"},
        )

    async def test_a_full_pool_still_lets_another_tenant_reach_its_share(
        self, client: AsyncClient, north: Tenant, south: Tenant
    ) -> None:
        file_id = await _hour(client)
        self._queue(south, 10)
        answers = [await transcribe(client, file_id) for _ in range(6)]
        assert [a.status_code for a in answers] == [202] * 5 + [429]  # 10 hours for two tenants
        again = await transcribe(client, (await upload(client, headers=other_headers()))["id"], headers=other_headers())
        assert error(again, 429)["details"]["quota"] == "pool_max_queued_hours"  # south: over its share

    async def test_the_share_shrinks_with_the_tenants_that_wait(
        self, client: AsyncClient, north: Tenant, south: Tenant
    ) -> None:
        file_id = await _hour(client)
        self._queue(south, 10)
        for name in ("east", "west", "centre"):
            self._queue(make_tenant(name), 1)
        answers = [await transcribe(client, file_id) for _ in range(3)]
        assert [a.status_code for a in answers] == [202, 202, 429]  # 10 / 5

    async def test_a_tenant_with_nothing_queued_gets_one_job_in_whatever_its_length(
        self, client: AsyncClient, north: Tenant, south: Tenant
    ) -> None:
        file_id = await _hour(client)
        self._queue(south, 10)
        with guard.unguarded(), begin() as conn:
            stored = conn.execute(select(files_table.c.media).where(files_table.c.id == uuid.UUID(file_id))).scalar()
            conn.execute(
                update(files_table)
                .where(files_table.c.id == uuid.UUID(file_id))
                .values(media={**(stored or {}), "duration_ms": 8 * HOUR_MS})
            )
        assert (await transcribe(client, file_id)).status_code == 202
        assert (await transcribe(client, file_id)).status_code == 429

    async def test_room_under_the_ceiling_is_for_everyone(
        self, client: AsyncClient, north: Tenant, south: Tenant
    ) -> None:
        file_id = await _hour(client)
        self._queue(north, 7)  # over half already
        self._queue(south, 1)
        assert (await transcribe(client, file_id)).status_code == 202

    async def test_other_pools_and_parked_jobs_do_not_count(
        self, client: AsyncClient, north: Tenant, south: Tenant
    ) -> None:
        file_id = await _hour(client)
        self._queue(north, 9)
        self._queue(south, 10)
        self._queue(south, 10, pool="inference")
        with begin() as conn:
            tenants.set_status(conn, south.id, "suspended")
        assert (await transcribe(client, file_id)).status_code == 202
        assert (await transcribe(client, file_id)).status_code == 429


class TestRetryAfter:
    @staticmethod
    def _finished(
        tenant: Tenant,
        minutes_ago: list[float],
        audio_ms: int = HOUR_MS,
        kind: str = "conversion",
        job_id: uuid.UUID | None = None,
    ) -> None:
        for minutes in minutes_ago:
            with begin(tenant.context) as conn:
                usage.add(conn, tenant.context, usage.Usage(kind=kind, audio_ms=audio_ms, job_id=job_id))
            with guard.unguarded(), begin() as conn:
                newest = select(usage_records.c.id).order_by(usage_records.c.id.desc()).limit(1).scalar_subquery()
                at = utc_after(-60 * minutes)
                conn.execute(update(usage_records).where(usage_records.c.id == newest).values(at=at))

    async def _refused(self, client: AsyncClient) -> int:
        resp = await transcribe(client, (await upload(client))["id"])
        assert error(resp, 429)["code"] == "queue_full"
        return int(resp.headers["Retry-After"])

    async def test_one_place_at_the_pace_of_the_last_hour(self, client: AsyncClient, north: Tenant) -> None:
        _quota(north, "max_queued_jobs", 1)
        await create_job(client)
        self._finished(north, [40, 30, 20, 10], kind="transcription")  # 3 more in 40 minutes
        assert 795 <= await self._refused(client) <= 815

    async def test_audio_over_the_limit(self, client: AsyncClient, north: Tenant) -> None:
        _quota(north, "max_queued_audio_hours", 1)
        job = await create_job(client)
        with guard.unguarded(), begin() as conn:
            conn.execute(update(jobs_table).where(jobs_table.c.id == uuid.UUID(job["id"])).values(audio_ms=HOUR_MS * 2))
        self._finished(north, [10, 5])  # an hour of audio in 10 minutes; one hour too many is queued
        assert 595 <= await self._refused(client) <= 615

    async def test_the_pool_ceiling_uses_the_tenants_own_pace(
        self, client: AsyncClient, north: Tenant, south: Tenant, test_settings, monkeypatch
    ) -> None:
        monkeypatch.setattr(test_settings, "pool_max_queued_hours", 1)
        job = await create_job(client)
        with guard.unguarded(), begin() as conn:
            conn.execute(update(jobs_table).where(jobs_table.c.id == uuid.UUID(job["id"])).values(audio_ms=HOUR_MS * 2))
        self._finished(south, [20, 10, 5])
        assert await self._refused(client) == 60  # nothing of north's own to go by
        self._finished(north, [20, 10, 5], kind="transcription")
        assert await self._refused(client) == 60  # nor of this pool: the job waits for ``media``
        self._finished(north, [10, 5])
        assert 595 <= await self._refused(client) <= 615

    async def test_a_split_conversion_counts_its_input_once(self, client: AsyncClient, north: Tenant) -> None:
        """Its usage record holds the audio of every output."""
        _quota(north, "max_queued_audio_hours", 1)
        job = uuid.UUID((await create_job(client))["id"])
        with guard.unguarded(), begin() as conn:
            conn.execute(update(jobs_table).where(jobs_table.c.id == job).values(audio_ms=HOUR_MS * 2))
            done = jobs.create(
                conn,
                north.context,
                jobs.NewJob(new_id(), {}, type="conversion", pool="media", audio_ms=HOUR_MS, trace_parent=None),
            )
            assert jobs.cancel(conn, north.context, done.id) is not None
        self._finished(north, [10, 5], audio_ms=6 * HOUR_MS, job_id=done.id)
        assert 595 <= await self._refused(client) <= 615

    async def test_it_never_waits_for_more_than_the_tenants_queue(self, client: AsyncClient, north: Tenant) -> None:
        """Ten hours do not fit beside six minutes of queue: after those six minutes it is as
        empty as it gets."""
        _quota(north, "max_queued_audio_hours", 10)
        job = uuid.UUID((await create_job(client))["id"])
        with guard.unguarded(), begin() as conn:
            conn.execute(update(jobs_table).where(jobs_table.c.id == job).values(audio_ms=HOUR_MS // 10))
        self._finished(north, [10, 5])
        file_id = await _hour(client)
        with guard.unguarded(), begin() as conn:
            media = {"duration_ms": 10 * HOUR_MS, "audio_streams": []}
            conn.execute(update(files_table).where(files_table.c.id == uuid.UUID(file_id)).values(media=media))
        resp = await transcribe(client, file_id)
        assert error(resp, 429)["code"] == "queue_full"
        assert 58 <= int(resp.headers["Retry-After"]) <= 63

    @pytest.mark.parametrize(
        ("ago", "expected"),
        [([], 60), ([10], 60), ([90, 80], 60), ([59, 58], 900), ([0.05] * 50, 5)],
        ids=["no-history", "one-job", "too-old", "slow", "fast"],
    )
    async def test_fallback_and_bounds(self, client: AsyncClient, north: Tenant, ago, expected: int) -> None:
        _quota(north, "max_queued_jobs", 1)
        await create_job(client)
        self._finished(north, ago)
        assert await self._refused(client) == expected

    async def test_never_more_than_a_quarter_of_an_hour(self, client: AsyncClient, north: Tenant) -> None:
        _quota(north, "max_queued_audio_hours", 1)
        job = await create_job(client)
        with guard.unguarded(), begin() as conn:
            where = jobs_table.c.id == uuid.UUID(job["id"])
            conn.execute(update(jobs_table).where(where).values(audio_ms=HOUR_MS * 100))
        self._finished(north, [30, 15])
        assert await self._refused(client) == 900

    async def test_recognize_calls_are_no_jobs(self, client: AsyncClient, north: Tenant) -> None:
        _quota(north, "max_queued_jobs", 1)
        await create_job(client)
        self._finished(north, [30, 20, 10], kind="recognize")
        assert await self._refused(client) == 60


async def test_the_job_quota_holds_for_requests_at_the_same_moment(client: AsyncClient, north: Tenant) -> None:
    file_id = (await upload(client))["id"]
    _quota(north, "max_queued_jobs", 3)
    answers = await asyncio.gather(*(transcribe(client, file_id) for _ in range(8)))
    assert sorted(a.status_code for a in answers) == [202] * 3 + [429] * 5
