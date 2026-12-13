"""What a transcription of a file nobody probed counts with: the length in the header of a WAV,
AIFF or FLAC, which the media worker's probe replaces. A header is a client's word."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from specivo_speech.api.v1.services import reservations
from specivo_speech.core.ids import new_id
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, files, jobs, tenants, usage, workers
from specivo_speech.store.rows import JobRow
from specivo_speech.store.tables import files as files_table
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.workers.daemon import Worker
from tests import helpers, media_samples
from tests.conftest import Tenant, auth_headers
from tests.test_audio_header import aiff, flac, wav
from tests.v1 import error, transcribe, upload

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

HOUR_MS = 3_600_000


def _quota(tenant: Tenant, name: str, value: Any) -> None:
    with begin() as conn:
        assert tenants.set_quota(conn, tenant.id, name, value)


def _job(tenant: Tenant, job_id: str) -> JobRow:
    with begin(tenant.context) as conn:
        found = jobs.get(conn, tenant.context, uuid.UUID(job_id))
    assert found is not None
    return found


def _counted(tenant: Tenant, job_id: str, audio_ms: int) -> None:
    """The job counts as this much since its submit."""
    with guard.unguarded(), begin(tenant.context) as conn:
        conn.execute(update(jobs_table).where(jobs_table.c.id == uuid.UUID(job_id)).values(audio_ms=audio_ms))


async def _retry(client: AsyncClient, job_id: str) -> Any:
    return await client.post(f"/v1/jobs/{job_id}/retry", headers=auth_headers())


async def _uploaded(client: AsyncClient, content: bytes, says: int) -> str:
    """A file that counts as ``says`` bytes without sending them."""
    file_id = (await upload(client, content=content))["id"]
    with guard.unguarded(), begin() as conn:
        conn.execute(update(files_table).where(files_table.c.id == uuid.UUID(file_id)).values(bytes=says))
    return file_id


@pytest.mark.parametrize(
    ("head", "size"),
    [(wav(), 192_000 * 3600), (aiff(), 176_400 * 3600), (flac(48_000 * 3600), 300_000_000)],
    ids=["wav", "aiff", "flac"],
)
async def test_an_hour_counts_as_an_hour(client: AsyncClient, north: Tenant, head: bytes, size: int) -> None:
    """691 MB of WAV would be 12 hours by its size, over every limit here."""
    file_id = await _uploaded(client, head + bytes(1000), size)
    _quota(north, "audio_hours_per_day", 2.5)
    _quota(north, "max_queued_audio_hours", 2.5)
    resp = await transcribe(client, file_id)
    assert resp.status_code == 202, resp.text
    assert _job(north, resp.json()["id"]).audio_ms == HOUR_MS
    assert (await transcribe(client, file_id)).status_code == 202
    assert error(await transcribe(client, file_id), 429)["details"]["quota"] == "max_queued_audio_hours"


async def test_an_upload_in_the_same_call_too(client: AsyncClient, north: Tenant, tmp_path: Path) -> None:
    content = media_samples.tone(tmp_path / "t.wav", secs=8).read_bytes()  # 353 kB: 22 s by its size
    part = {"file": ("t.mp3", content, "audio/mpeg")}
    resp = await client.post("/v1/transcriptions", files=part, headers=auth_headers())
    assert resp.status_code == 202, resp.text
    assert abs((_job(north, resp.json()["id"]).audio_ms or 0) - 8000) < 20


async def test_any_other_file_counts_by_its_size(client: AsyncClient, north: Tenant) -> None:
    resp = await transcribe(client, await _uploaded(client, b"ID3" + bytes(1000), 16_000 * 60))
    assert _job(north, resp.json()["id"]).audio_ms == 60_000


async def test_a_probe_wins_over_the_header(client: AsyncClient, north: Tenant) -> None:
    file_id = await _uploaded(client, wav() + bytes(1000), 192_000 * 3600)
    with begin(north.context) as conn:
        files.set_media(conn, north.context, uuid.UUID(file_id), {"duration_ms": 1234, "audio_streams": []})
    resp = await transcribe(client, file_id)
    assert _job(north, resp.json()["id"]).audio_ms == 1234


# -- a header that lies ---------------------------------------------------------------------


def _short_wav(directory: Path, rate: int = 16_000) -> bytes:
    """20 s of MP3 at 24 kbit/s in a WAV whose header states the most MP3 has."""
    made = directory / "lies.wav"
    media_samples.encoded_tone(made, "libmp3lame", 20, "-b:a", "24k")
    data = bytearray(made.read_bytes())
    at = data.index(b"fmt ") + 8
    data[at + 4 : at + 12] = rate.to_bytes(4, "little") + (10**9).to_bytes(4, "little")
    return bytes(data)


def _short_flac(directory: Path) -> bytes:
    """20 s of FLAC whose header states one sample."""
    data = bytearray(media_samples.tone(directory / "lies.flac", secs=20, fmt="flac").read_bytes())
    packed = int.from_bytes(data[18:26], "big")
    data[18:26] = (packed >> 36 << 36 | 1).to_bytes(8, "big")
    return bytes(data)


def _media_worker(test_settings: Any) -> Worker:
    worker_id = new_id()
    with begin() as conn:
        workers.register(conn, workers.NewWorker(id=worker_id, kind="media", host="node-1", version="0.4.0"))
    return Worker(
        worker_id=worker_id,
        manager=None,
        blobs=helpers.store_of(test_settings),
        config=QueueConfig(pools=("media",), heartbeat_secs=0.05, lease_secs=30, poll_secs=0.01),
        media_policy=MediaPolicy(threads=1),
    )


@pytest.mark.parametrize("lying", [_short_wav, _short_flac])
async def test_a_lying_header_gets_no_audio_past_the_quota(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, lying: Any
) -> None:
    """It may get a job queued, but not to a model: the media worker checks the real length."""
    file_id = (await upload(client, content=lying(tmp_path)))["id"]
    _quota(north, "audio_hours_per_day", 1)
    with begin(north.context) as conn:  # 15 seconds are left of the day
        usage.add(conn, north.context, usage.Usage(kind="transcription", audio_ms=HOUR_MS - 15_000))
    resp = await transcribe(client, file_id)
    assert resp.status_code == 202, resp.text
    assert (_job(north, resp.json()["id"]).audio_ms or 0) < 15_000
    assert _media_worker(test_settings).round(threading.Event())
    job = _job(north, resp.json()["id"])
    assert (job.status, (job.error or {}).get("code")) == ("failed", "quota_exceeded")
    with begin(north.context) as conn:
        assert files.recognition_copy(conn, north.context, uuid.UUID(file_id)) is None


async def test_several_jobs_on_one_lying_file_get_no_audio_past_the_quota(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """The first job prepares the recognition copy; the others find it and take its length,
    so each is counted and checked as if it had prepared the file itself."""
    file_id = (await upload(client, content=_short_flac(tmp_path)))["id"]
    _quota(north, "audio_hours_per_day", 1)
    with begin(north.context) as conn:  # 45 seconds are left of the day: two of the six
        usage.add(conn, north.context, usage.Usage(kind="transcription", audio_ms=HOUR_MS - 45_000))
    ids = []
    for _ in range(6):
        resp = await transcribe(client, file_id)
        assert resp.status_code == 202, resp.text
        ids.append(resp.json()["id"])
    said = _job(north, ids[0]).audio_ms or 0
    assert said * 6 < 45_000
    worker = _media_worker(test_settings)
    for _ in ids:
        assert worker.round(threading.Event())
    made = [_job(north, job_id) for job_id in ids]
    passed = [job for job in made if job.status == "queued"]
    assert len(passed) == 2 and {job.pool for job in passed} == {"inference"}
    assert all(abs((job.audio_ms or 0) - 20_000) < 100 for job in passed)  # what every limit counts from now on
    assert {(job.error or {}).get("code") for job in made if job.status == "failed"} == {"quota_exceeded"}
    assert error(await transcribe(client, file_id), 429)["details"]["quota"] == "audio_hours_per_day"


async def test_jobs_that_turn_out_longer_do_not_pass_the_queues_limit(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """Each counts as nothing at submit. Once its real length is known, the queue has room for
    two of the six."""
    file_id = (await upload(client, content=_short_flac(tmp_path)))["id"]
    _quota(north, "max_queued_audio_hours", 50 / 3600)
    ids = [(await transcribe(client, file_id)).json()["id"] for _ in range(6)]
    worker = _media_worker(test_settings)
    for _ in ids:
        assert worker.round(threading.Event())
    made = [_job(north, job_id) for job_id in ids]
    assert sorted(job.status for job in made) == ["failed"] * 4 + ["queued"] * 2
    assert {(job.error or {}).get("code") for job in made if job.status == "failed"} == {"quota_exceeded"}
    refused = next(str(job.id) for job in made if job.status == "failed")
    with begin(north.context) as conn:
        assert abs(consumption.open_jobs(conn, north.context).queued_audio_ms - 40_000) < 200
    for again in (await _retry(client, refused), await transcribe(client, file_id)):
        assert error(again, 429)["details"]["quota"] == "max_queued_audio_hours"
    _quota(north, "max_queued_audio_hours", 70 / 3600)
    assert (await _retry(client, refused)).status_code == 200
    assert worker.round(threading.Event())
    assert (_job(north, refused).status, _job(north, refused).pool) == ("queued", "inference")


async def test_a_job_as_long_as_it_said_is_not_refused_for_the_queue(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """While it is prepared it is not in the queue, so others may take its place there."""
    content = media_samples.encoded_tone(tmp_path / "t.wav", "pcm_s16le", 20).read_bytes()
    file_id = (await upload(client, content=content))["id"]
    ids = [(await transcribe(client, file_id)).json()["id"] for _ in range(2)]
    for job_id in ids:
        _counted(north, job_id, 19_995)  # what an encoder adds is no growth
    _quota(north, "max_queued_audio_hours", 20 / 3600)
    assert _media_worker(test_settings).round(threading.Event())
    made = {(job.status, job.pool, job.audio_ms) for job in (_job(north, job_id) for job_id in ids)}
    assert made == {("queued", "inference", 20_000), ("queued", "media", 19_995)}


@pytest.mark.parametrize("prepared", [False, True])
async def test_a_refused_job_keeps_its_length_so_a_retry_costs_nothing(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, prepared: bool
) -> None:
    file_id = (await upload(client, content=_short_flac(tmp_path)))["id"]
    worker = _media_worker(test_settings)
    ids = [(await transcribe(client, file_id)).json()["id"] for _ in range(1 + prepared)]
    if prepared:  # the other job makes the recognition copy
        assert worker.round(threading.Event())
    job_id = next(each for each in ids if _job(north, each).pool == "media")
    _quota(north, "audio_hours_per_day", 1)
    with begin(north.context) as conn:
        usage.add(conn, north.context, usage.Usage(kind="transcription", audio_ms=HOUR_MS - 15_000))
    assert worker.round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, (job.error or {}).get("code")) == ("failed", "quota_exceeded")
    assert abs((job.audio_ms or 0) - 20_000) < 100
    with begin(north.context) as conn:
        kept = files.get(conn, north.context, uuid.UUID(file_id))
        copy = files.recognition_copy(conn, north.context, uuid.UUID(file_id))
    assert kept is not None and abs((kept.media or {})["duration_ms"] - 20_000) < 100
    assert (copy is not None) is prepared
    for _ in range(3):
        refused = error(await _retry(client, job_id), 429)
        assert refused["details"]["quota"] == "audio_hours_per_day"
    assert error(await transcribe(client, file_id), 429)["details"]["quota"] == "audio_hours_per_day"


async def test_a_rate_mp3_does_not_have_counts_by_the_size(client: AsyncClient, north: Tenant, tmp_path: Path) -> None:
    content = _short_wav(tmp_path, rate=768_000)
    job_id = (await transcribe(client, (await upload(client, content=content))["id"])).json()["id"]
    assert _job(north, job_id).audio_ms == len(content) // 16


@pytest.mark.parametrize("kind", ["conversion", "edit"])
async def test_a_conversion_and_an_edit_store_the_probed_length(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, kind: str
) -> None:
    made = media_samples.encoded_tone(tmp_path / "t.mp3", "libmp3lame", 20, "-b:a", "24k")
    file_id = (await upload(client, content=made.read_bytes()))["id"]
    asked = {"preset": "playback"} if kind == "conversion" else {"operations": [{"start_ms": 0, "end_ms": 500}]}
    resp = await client.post(f"/v1/{kind}s", json={"file_id": file_id, **asked}, headers=auth_headers())
    assert resp.status_code == 202, resp.text
    assert (_job(north, resp.json()["id"]).audio_ms or 0) < 15_000
    assert _media_worker(test_settings).round(threading.Event())
    job = _job(north, resp.json()["id"])
    assert abs((job.audio_ms or 0) - 20_000) < 100, job.error


async def test_an_upload_is_looked_at_before_it_is_stored(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever ends the request between the two leaves no content without a row."""

    async def gone(upload: object) -> None:
        raise RuntimeError("the client went away")

    monkeypatch.setattr(reservations, "peek_upload", gone)
    part = {"file": ("t.wav", media_samples.tone(tmp_path / "t.wav").read_bytes(), "audio/wav")}
    with pytest.raises(RuntimeError):
        await client.post("/v1/transcriptions", files=part, headers=auth_headers())
    assert list(helpers.store_of(test_settings).list("t/")) == []
