"""Conversion jobs end to end: ``POST /v1/conversions``, a media worker in this process
with the real ffmpeg, the outputs as files, the job's result, webhooks, deletion.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from specivo_speech.blob.base import BlobStore
from specivo_speech.core.errors import MEDIA_REFUSALS
from specivo_speech.core.ids import new_id
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, jobs, workers
from specivo_speech.store.tables import outbox_events, usage_records
from specivo_speech.webhooks import dispatch, signing
from specivo_speech.workers.daemon import Worker
from tests import helpers, media_samples
from tests.conftest import Tenant, auth_headers, other_headers
from tests.v1 import error, field_codes, upload
from tests.webhook_receiver import Receiver, running_receiver
from tests.webhooks_kit import config, local_settings, register


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


def _worker(store: BlobStore, pools: tuple[str, ...] = ("media",), encoders: list[str] | None = None) -> Worker:
    worker_id = new_id()
    with begin() as conn:
        workers.register(
            conn,
            workers.NewWorker(
                id=worker_id, kind=pools[0], host="node-1", version="0.2.0", pool=",".join(pools), encoders=encoders
            ),
        )
    queue = QueueConfig(
        pools=pools, heartbeat_secs=0.05, lease_secs=30, backoff_secs=60, poll_secs=0.01, shutdown_grace_secs=5
    )
    policy = MediaPolicy(threads=1, encoders=frozenset(encoders) if encoders is not None else None)
    return Worker(worker_id=worker_id, manager=None, blobs=store, config=queue, media_policy=policy)


async def _convert(client: AsyncClient, file_id: str, headers=None, **options: Any):
    return await client.post("/v1/conversions", json={"file_id": file_id, **options}, headers=headers or auth_headers())


async def _job(client: AsyncClient, job_id: str) -> dict[str, Any]:
    resp = await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _file(client: AsyncClient, file_id: str) -> dict[str, Any]:
    resp = await client.get(f"/v1/files/{file_id}", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rows(table) -> list[dict[str, Any]]:
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


def _probe(data: bytes, directory: Path, name: str) -> dict[str, Any]:
    path = directory / name
    path.write_bytes(data)
    found = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        check=True,
    )
    return json.loads(found.stdout)


def _file_keys(store: BlobStore, tenant: Tenant) -> list[str]:
    return sorted(i.key for i in store.list(f"t/{tenant.id}/") if "/files/" in i.key)


async def _video_file(client: AsyncClient, tmp_path: Path, secs: float = 2.0) -> dict[str, Any]:
    return await upload(
        client, media_samples.video(tmp_path / "meeting.mp4", secs=secs).read_bytes(), part_name="m.mp4"
    )


# -- the storage the outputs take, once the input is probed ------------------------------------------


def _quiet_opus(path: Path, secs: int) -> bytes:
    """Low bit rate: far longer than its size says at ``ADMISSION_AUDIO_KBPS``."""
    source = f"anoisesrc=r=48000:a=0.1:d={secs}"
    codec = ("-ac", "1", "-c:a", "libopus", "-b:a", "24k", "-f", "ogg")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, *codec, str(path)], check=True)
    return path.read_bytes()


def _stored_job(tenant: Tenant, job_id: str):
    with begin(tenant.context) as conn:
        job = jobs.get(conn, tenant.context, uuid.UUID(job_id))
    assert job is not None
    return job


@pytest.mark.parametrize("limit", ["none", "tenant", "deployment"])
async def test_the_probe_corrects_what_the_job_reserves(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch, limit: str
) -> None:
    """A minute of Opus at 24 kbit/s: the submit takes it for some 11 seconds. With the real
    length it fits in the quota or not, and then nothing is written."""
    from specivo_speech.store.repos import tenants
    from specivo_speech.workers import conversion_job

    store = helpers.store_of(test_settings)
    source = await upload(client, _quiet_opus(tmp_path / "a.ogg", 60), part_name="a.ogg")
    job_id = (await _convert(client, source["id"], preset="archive")).json()["id"]
    submitted = _stored_job(north, job_id).reserved_bytes
    assert submitted is not None and submitted < 3_000_000
    policy = MediaPolicy(threads=1, tenant_storage_gb=0.005 if limit == "deployment" else 0)
    if limit == "tenant":
        with begin() as conn:
            tenants.set_quota(conn, north.id, "storage_gb", 0.005)
    seen: list[int | None] = []
    store_all = conversion_job._store_all

    def watched(*args: Any):  # runs only once the tools have written
        seen.append(_stored_job(north, job_id).reserved_bytes)
        return store_all(*args)

    monkeypatch.setattr(conversion_job, "_store_all", watched)
    worker = _worker(store)
    worker.media_policy = policy
    assert worker.round(threading.Event())
    job = _stored_job(north, job_id)
    media = (await _file(client, source["id"]))["media"]
    assert media["duration_ms"] == pytest.approx(60_000, abs=100)  # kept, also by a refused job
    if limit == "none":
        assert job.status == "succeeded" and seen == [pytest.approx(60 * 48_000 * 3, rel=0.02)]
        return
    assert job.status == "failed" and seen == []
    assert job.error is not None and job.error["code"] == "quota_exceeded"
    assert len(_file_keys(store, north)) == 1  # the upload
    with begin() as conn:
        tenants.set_quota(conn, north.id, "storage_gb", 0.005)
    again = error(await _convert(client, source["id"], preset="archive"), 413)
    assert again["details"]["quota"] == "storage_gb" and again["retryable"] is False


async def test_a_job_that_needs_less_than_it_reserved_is_never_refused(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """The quota was lowered after the submit."""
    from specivo_speech.store.repos import tenants

    source = await upload(client, media_samples.tone(tmp_path / "a.wav", secs=2).read_bytes())
    job_id = (await _convert(client, source["id"], preset="archive")).json()["id"]
    with begin() as conn:
        tenants.set_quota(conn, north.id, "storage_gb", 0.000001)
    assert _worker(helpers.store_of(test_settings)).round(threading.Event())
    assert _stored_job(north, job_id).status == "succeeded"


# -- the done condition: a video in, a verified playback copy out ----------------------------------


async def test_a_video_goes_in_and_a_verified_playback_copy_comes_out(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _video_file(client, tmp_path)
    resp = await _convert(client, source["id"], preset="playback", loudness="speech", client_ref="upload-4821")
    assert resp.status_code == 202, resp.text
    job = resp.json()
    assert resp.headers["location"] == f"/v1/jobs/{job['id']}"
    assert (job["type"], job["status"], job["input_file_id"], job["client_ref"]) == (
        "conversion",
        "queued",
        source["id"],
        "upload-4821",
    )
    assert job["request"]["conversion"] == {
        "preset": "playback",
        "format": None,
        "container": "webm",
        "channels": "mono",
        "loudness": "speech",
        "stream": 0,
        "start_ms": None,
        "end_ms": None,
        "retention": {"source": "keep"},
    }

    # an inference-only worker never takes it; a media worker does
    assert not _worker(store, ("inference",)).round(threading.Event())
    assert _worker(store).round(threading.Event())
    done = await _job(client, job["id"])
    assert done["status"] == "succeeded", done["error"]
    result = done["result"]
    (output_id,) = result["output_file_ids"]
    (described,) = result["outputs"]
    assert described["file_id"] == output_id and described["channel"] is None
    assert {k: described[k] for k in ("container", "codec", "sample_rate", "channels", "bitrate_kbps")} == {
        "container": "webm",
        "codec": "opus",
        "sample_rate": 48000,
        "channels": 1,
        "bitrate_kbps": 32,
    }
    assert abs(described["duration_ms"] - 2000) < 250
    time_map = result["time_map"]
    assert (time_map["format"], time_map["identity"], time_map["source_file_id"]) == (
        "speech-time-map",
        True,
        source["id"],
    )
    assert [s["kind"] for s in time_map["spans"]] == ["keep"]
    with begin() as conn:
        kinds = [e.kind for e in helpers_events(conn, north, job["id"])]
    assert {"claimed", "converting", "succeeded"} <= set(kinds)

    # the output is a file of its own, made from the source; the source got its probe
    output = await _file(client, output_id)
    assert (output["role"], output["derived_from"], output["status"]) == ("converted", source["id"], "ready")
    assert output["media"]["audio_streams"][0]["codec"] == "opus" and not output["media"]["has_video"]
    assert (await _file(client, source["id"]))["media"]["has_video"]

    # what it holds, as a client downloads it
    content = await client.get(f"/v1/files/{output_id}/content", headers=auth_headers())
    assert content.status_code == 200
    found = _probe(content.content, tmp_path, "copy.webm")
    assert found["format"]["format_name"] == "matroska,webm"
    assert [(s["codec_type"], s["codec_name"], s["channels"]) for s in found["streams"]] == [("audio", "opus", 1)]
    assert abs(float(found["format"]["duration"]) - 2.0) < 0.25

    # usage, the outbox event, no scratch left
    (used,) = [r for r in _rows(usage_records) if r["kind"] == "conversion"]
    assert used["job_id"] == uuid.UUID(job["id"]) and used["audio_ms"] > 1500
    assert [r["type"] for r in _rows(outbox_events)] == ["job.succeeded"]
    assert store.scratch_dir is None or list(store.scratch_dir.iterdir()) == []


def helpers_events(conn, tenant: Tenant, job_id: str):
    from specivo_speech.store.repos import job_events

    return job_events.list_for_job(conn, tenant.context, uuid.UUID(job_id))


@pytest.mark.parametrize(
    ("options", "codec", "rate", "channels", "outputs"),
    [
        ({"preset": "playback", "container": "ogg"}, "opus", 48000, 1, 1),
        ({"preset": "playback-aac"}, "aac", 44100, 1, 1),
        ({"preset": "recognition"}, "flac", 16000, 1, 1),
        ({"preset": "archive"}, "flac", 44100, 2, 1),
        ({"preset": "playback", "channels": "split"}, "opus", 48000, 1, 2),
        ({"preset": "playback", "channels": "keep"}, "opus", 48000, 2, 1),
    ],
)
async def test_each_preset_through_the_api(
    client: AsyncClient,
    test_settings,
    tmp_path: Path,
    options: dict,
    codec: str,
    rate: int,
    channels: int,
    outputs: int,
) -> None:
    store = helpers.store_of(test_settings)
    source = await _video_file(client, tmp_path, secs=1.0)
    resp = await _convert(client, source["id"], **options)
    assert resp.status_code == 202, resp.text
    assert _worker(store).round(threading.Event())
    done = await _job(client, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    assert len(done["result"]["output_file_ids"]) == outputs
    for index, output_id in enumerate(done["result"]["output_file_ids"]):
        (stream,) = (await _file(client, output_id))["media"]["audio_streams"]
        assert (stream["codec"], stream["sample_rate"], stream["channels"]) == (codec, rate, channels)
        assert done["result"]["outputs"][index]["channel"] == (index if outputs > 1 else None)


async def test_a_clip_returns_its_time_map(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav", secs=3).read_bytes(), part_name="t.wav")
    resp = await _convert(client, source["id"], preset="recognition", start_ms=500, end_ms=2000)
    assert _worker(store).round(threading.Event())
    done = await _job(client, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    spans = done["result"]["time_map"]["spans"]
    assert [s["kind"] for s in spans] == ["cut", "keep", "cut"]
    assert (spans[1]["src_start_ms"], spans[1]["out_start_ms"]) == (500, 0)
    assert abs(spans[1]["src_end_ms"] - 2000) < 250 and done["result"]["time_map"]["source_duration_ms"] == 3000


# -- validation --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "field"),
    [
        ({"preset": "archive", "container": "ogg"}, "container"),
        ({"preset": "recognition", "loudness": "speech"}, "loudness"),
        ({"preset": "recognition", "channels": "keep"}, "channels"),
        ({"preset": "playback", "start_ms": 1000, "end_ms": 1050}, "end_ms"),
        ({"preset": "mp3"}, "preset"),
        ({"preset": "playback", "stream": 300}, "stream"),
        ({"preset": "playback", "codec": "mp3"}, "codec"),
        ({}, "preset"),
    ],
)
async def test_options_the_preset_does_not_take_are_422(client: AsyncClient, options: dict, field: str) -> None:
    source = await upload(client)
    resp = await _convert(client, source["id"], **options)
    assert field in [f for _, f, _ in field_codes(resp)]


async def test_a_probed_file_is_checked_for_its_stream_and_length(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), part_name="t.wav")
    first = await _convert(client, source["id"], preset="archive")
    assert _worker(store).round(threading.Event())  # the probe is stored on the file now
    assert (await _job(client, first.json()["id"]))["status"] == "succeeded"
    assert field_codes(await _convert(client, source["id"], preset="playback", stream=1)) == [
        ("body", "stream", "invalid_value")
    ]
    assert field_codes(await _convert(client, source["id"], preset="playback", start_ms=1000)) == [
        ("body", "start_ms", "invalid_value")
    ]


async def test_the_file_must_be_the_callers_and_ready(client: AsyncClient) -> None:
    source = await upload(client)
    assert error(await _convert(client, source["id"], other_headers(), preset="playback"), 404)["code"] == "not_found"
    assert error(await _convert(client, str(new_id()), preset="playback"), 404)["code"] == "not_found"
    assert (await client.delete(f"/v1/files/{source['id']}", headers=auth_headers())).status_code == 204
    assert error(await _convert(client, source["id"], preset="playback"), 409)["code"] == "file_deleted"


async def test_json_only_and_an_idempotency_key_replays(client: AsyncClient) -> None:
    source = await upload(client)
    form = await client.post("/v1/conversions", data={"file_id": source["id"]}, headers=auth_headers())
    assert error(form, 415)["code"] == "unsupported_media_type"
    headers = {**auth_headers(), "Idempotency-Key": "convert-1"}
    first = await _convert(client, source["id"], headers, preset="playback")
    again = await _convert(client, source["id"], headers, preset="playback")
    assert (first.status_code, again.status_code) == (202, 202)
    assert again.json()["id"] == first.json()["id"] and again.headers["idempotency-replayed"] == "true"
    other = await _convert(client, source["id"], headers, preset="archive")
    assert error(other, 409)["code"] == "idempotency_key_reused"


async def test_a_priority_above_the_tenants_is_refused(client: AsyncClient) -> None:
    source = await upload(client)
    resp = await _convert(client, source["id"], preset="playback", priority=9)
    assert error(resp, 422)["code"] == "priority_not_allowed"


# -- failures ----------------------------------------------------------------------------------


async def test_a_truncated_output_fails_the_job_and_nothing_is_kept(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.media import convert as media_convert

    real = media_convert.take_output

    def truncated(path: Path, target_dir: Path, max_bytes: int) -> Path:
        copy = real(path, target_dir, max_bytes)
        copy.write_bytes(copy.read_bytes()[: copy.stat().st_size // 2])
        return copy

    monkeypatch.setattr(media_convert, "take_output", truncated)
    store = helpers.store_of(test_settings)
    source = await _video_file(client, tmp_path)
    before = _file_keys(store, north)
    resp = await _convert(client, source["id"], preset="playback")
    assert _worker(store).round(threading.Event())
    job = await _job(client, resp.json()["id"])
    assert (job["status"], job["result"], job["attempt"]) == ("failed", None, 1)
    assert job["error"] == {
        "code": "media_check_failed",
        "message": MEDIA_REFUSALS["media_check_failed"],
        "stage": None,
        "retryable": False,
    }
    assert _file_keys(store, north) == before
    listed = await client.get("/v1/files", params={"role": "converted"}, headers=auth_headers())
    assert listed.json()["data"] == []
    assert [r["type"] for r in _rows(outbox_events)] == ["job.failed"]


async def test_a_stream_the_file_lacks_fails_the_job_when_it_was_not_probed(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    resp = await _convert(client, source["id"], preset="playback", stream=2)
    assert resp.status_code == 202
    assert _worker(store).round(threading.Event())
    assert (await _job(client, resp.json()["id"]))["error"]["code"] == "stream_not_found"


async def test_a_hostile_file_fails_with_its_fixed_code(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    outside = media_samples.tone(tmp_path / "outside.wav")
    playlist = media_samples.hls_playlist(tmp_path / "voice.mp3", outside)
    source = await upload(client, playlist.read_bytes(), part_name="voice.mp3")
    resp = await _convert(client, source["id"], preset="playback")
    assert _worker(store).round(threading.Event())
    assert (await _job(client, resp.json()["id"]))["error"]["code"] == "format_not_allowed"


# -- deletion and retention ----------------------------------------------------------------------


async def test_deleting_the_job_deletes_its_outputs_but_never_its_input(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _video_file(client, tmp_path, secs=1.0)
    resp = await _convert(client, source["id"], preset="playback", channels="split")
    job_id = resp.json()["id"]
    queued = await client.delete(f"/v1/jobs/{job_id}", headers=auth_headers())
    assert error(queued, 409)["code"] == "job_active"
    assert _worker(store).round(threading.Event())
    outputs = (await _job(client, job_id))["result"]["output_file_ids"]
    assert len(outputs) == 2

    # an output being read by another job is not deleted from under it
    reading = await _convert(client, outputs[0], preset="archive")
    assert reading.status_code == 202, reading.text
    busy = await client.delete(f"/v1/jobs/{job_id}", headers=auth_headers())
    assert error(busy, 409)["code"] == "file_in_use"
    assert (await client.post(f"/v1/jobs/{reading.json()['id']}/cancel", headers=auth_headers())).status_code == 200

    assert (await client.delete(f"/v1/jobs/{job_id}", headers=auth_headers())).status_code == 204
    assert (await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())).status_code == 404
    for output_id in outputs:
        gone = await _file(client, output_id)
        assert gone["status"] == "deleted" and gone["deleted_at"]
    kept = await _file(client, source["id"])
    assert kept["status"] == "ready"
    with begin() as conn:
        row = files.get(conn, north.context, uuid.UUID(source["id"]))
    assert row is not None and _file_keys(store, north) == [row.blob_key]


async def test_delete_on_success_releases_the_source(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    resp = await _convert(client, source["id"], preset="playback", retention={"source": "delete_on_success"})
    assert _worker(store).round(threading.Event())
    job = await _job(client, resp.json()["id"])
    assert job["status"] == "succeeded"
    assert (await _file(client, source["id"]))["status"] == "deleted"
    assert (await _file(client, job["result"]["output_file_ids"][0]))["status"] == "ready"


async def test_deleting_the_source_deletes_its_conversions_with_a_receipt(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """A conversion holds the source's audio: deleting the source deletes it too, and the
    receipt lists both (the source first)."""
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    resp = await _convert(client, source["id"], preset="archive")
    assert _worker(store).round(threading.Event())
    (output_id,) = (await _job(client, resp.json()["id"]))["result"]["output_file_ids"]
    deleted = await client.delete(f"/v1/files/{source['id']}", headers=auth_headers())
    assert deleted.status_code == 204
    receipt = await client.get(f"/v1/deletion-receipts/{deleted.headers['deletion-receipt']}", headers=auth_headers())
    assert receipt.status_code == 200, receipt.text
    body = receipt.json()
    assert (body["cause"], body["file_ids"], body["blobs"], body["blobs_removed"]) == (
        "api",
        [source["id"], output_id],
        2,
        2,
    )
    assert body["completed_at"] and body["key_id"]
    gone = await _file(client, output_id)
    assert gone["status"] == "deleted" and gone["filename"] is None
    assert _file_keys(store, north) == []


async def test_a_cancelled_queued_conversion_writes_nothing(client: AsyncClient, test_settings, north: Tenant) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client)
    resp = await _convert(client, source["id"], preset="playback")
    assert (await client.post(f"/v1/jobs/{resp.json()['id']}/cancel", headers=auth_headers())).status_code == 200
    assert not _worker(store).round(threading.Event())
    with begin() as conn:
        row = jobs.get(conn, north.context, uuid.UUID(resp.json()["id"]))
    assert row is not None and row.status == "cancelled"


# -- webhooks ----------------------------------------------------------------------------------


@pytest.fixture
def receiver():
    with running_receiver() as r:
        yield r


async def test_a_receiver_gets_job_succeeded_and_job_failed_for_conversions(
    client: AsyncClient, receiver: Receiver, test_settings, tmp_path: Path
) -> None:
    endpoint = await register(client, receiver.url)
    store = helpers.store_of(test_settings)
    good = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    bad = await upload(client, b"not media at all", part_name="x.mp3")
    ok = (await _convert(client, good["id"], preset="playback")).json()["id"]
    failed = (await _convert(client, bad["id"], preset="playback")).json()["id"]
    assert _worker(store).round(threading.Event()) and _worker(store).round(threading.Event())

    assert dispatch.fan_out() == 2
    assert [o.ok for o in dispatch.deliver_due(config())] == [True, True]
    events = {}
    for request in receiver.received:
        signing.verify(endpoint["secret"], request.body, request.headers, now=int(time.time()))
        body = json.loads(request.body)
        events[body["data"]["job"]["id"]] = body
    assert events[ok]["type"] == "job.succeeded" and events[ok]["data"]["job"]["type"] == "conversion"
    assert events[ok]["data"]["job"]["result"]["output_file_ids"]
    assert events[failed]["type"] == "job.failed"
    assert events[failed]["data"]["job"]["error"]["code"] == "unsupported_input"


# -- the worker's own edges ------------------------------------------------------------------------


def _blob_keys(store: BlobStore) -> list[str]:
    return sorted(i.key for i in store.list("t/"))


async def test_a_clip_of_a_video_leaves_the_source_duration_unknown(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    """A video header's duration is not measured by a clip: not stored, not mapped."""
    store = helpers.store_of(test_settings)
    source = await _video_file(client, tmp_path)
    resp = await _convert(client, source["id"], preset="playback", start_ms=200, end_ms=900)
    assert _worker(store).round(threading.Event())
    done = await _job(client, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    time_map = done["result"]["time_map"]
    assert time_map["source_duration_ms"] is None
    assert [s["kind"] for s in time_map["spans"]] == ["cut", "keep"]
    assert (await _file(client, source["id"]))["media"] is None


async def test_an_input_deleted_while_it_is_converted_keeps_no_output(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.workers import conversion_job

    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    real = conversion_job.convert

    def deleted_meanwhile(*args, **kwargs):
        done = real(*args, **kwargs)
        with begin() as conn:
            files.mark_deleted(conn, north.context, uuid.UUID(source["id"]))
        return done

    monkeypatch.setattr(conversion_job, "convert", deleted_meanwhile)
    before = _blob_keys(store)
    resp = await _convert(client, source["id"], preset="playback")
    assert _worker(store).round(threading.Event())
    assert (await _job(client, resp.json()["id"]))["error"]["code"] == "source_missing"
    assert _blob_keys(store) == before
    assert (await client.get("/v1/files", params={"role": "converted"}, headers=auth_headers())).json()["data"] == []


async def test_a_lost_claim_writes_nothing_and_removes_the_outputs(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.workers import conversion_job

    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    monkeypatch.setattr(conversion_job.jobs, "succeed", lambda *a, **kw: False)
    before = _blob_keys(store)
    resp = await _convert(client, source["id"], preset="archive")
    _worker(store).round(threading.Event())
    with begin() as conn:
        row = jobs.get(conn, north.context, uuid.UUID(resp.json()["id"]))
    assert row is not None and row.status != "succeeded"
    assert _blob_keys(store) == before
    assert [r for r in _rows(usage_records) if r["kind"] == "conversion"] == []


async def test_a_stored_request_the_worker_cannot_run_fails_at_once(
    client: AsyncClient, north: Tenant, test_settings
) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client)
    job_id = new_id()
    with begin(north.context) as conn:
        jobs.create(
            conn,
            north.context,
            jobs.NewJob(
                id=job_id,
                type="conversion",
                request={  # as an older or newer API might store it: a preset this worker lacks
                    "conversion": {
                        "preset": "mp3",
                        "container": None,
                        "channels": "mono",
                        "loudness": "none",
                        "stream": 0,
                        "start_ms": None,
                        "end_ms": None,
                        "retention": {"source": "keep"},
                    }
                },
                input_file_id=uuid.UUID(source["id"]),
                trace_parent=None,
            ),
        )
    assert _worker(store).round(threading.Event())
    job = await _job(client, str(job_id))
    assert (job["status"], job["error"]["code"], job["error"]["retryable"]) == ("failed", "invalid_request", False)


async def test_a_conversion_killed_from_outside_is_retried_once_then_media_failed(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal

    from specivo_speech.media import runner

    real = runner._Run._judge

    def killed_outside(self, killed, result):
        if killed is None and "-map_chapters" in self.argv:  # the conversion, not the probe
            result = runner.ToolResult(-signal.SIGKILL, b"", "", result.seconds, cpu_secs=0.01)
        return real(self, killed, result)

    monkeypatch.setattr(runner._Run, "_judge", killed_outside)
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    job_id = (await _convert(client, source["id"], preset="playback")).json()["id"]
    assert _worker(store).round(threading.Event())
    with begin() as conn:
        row = jobs.get(conn, north.context, uuid.UUID(job_id))
    assert row is not None and (row.status, row.attempts) == ("queued", 1)
    helpers.make_due(north, uuid.UUID(job_id))
    assert _worker(store).round(threading.Event())
    job = await _job(client, job_id)
    assert (job["status"], job["error"]["code"]) == ("failed", "media_failed")


# -- preset availability (added in 0.3.0) -------------------------------------------------------


async def _presets(client: AsyncClient) -> dict[str, str]:
    resp = await client.get("/v1/capabilities", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    return {p["name"]: p["status"] for p in resp.json()["conversion_presets"]}


async def test_a_preset_the_media_workers_cannot_write_is_refused_at_submit(client: AsyncClient, test_settings) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client)
    assert set((await _presets(client)).values()) == {"unknown"}  # no media worker checked yet
    assert (await _convert(client, source["id"], preset="playback")).status_code == 202  # it waits for one
    _worker(store, encoders=["aac", "flac"])  # this worker's ffmpeg has no libopus
    assert await _presets(client) == {
        "playback": "unavailable",
        "playback-aac": "available",
        "recognition": "available",
        "archive": "available",
    }
    found = error(await _convert(client, source["id"], preset="playback"), 422)
    assert (found["code"], found["details"]) == ("preset_unavailable", {"preset": "playback"})
    assert (await _convert(client, source["id"], preset="playback-aac")).status_code == 202


async def test_a_container_the_media_workers_cannot_write_is_refused_at_submit(
    client: AsyncClient, test_settings
) -> None:
    from tests.conftest import operator_headers

    store = helpers.store_of(test_settings)
    source = await upload(client)
    _worker(store, encoders=["aac", "flac", "libopus"])  # also a worker that never looked for muxers
    assert set((await _presets(client)).values()) == {"available"}
    _worker(store, encoders=["-webm", "aac", "flac", "libopus"])
    assert await _presets(client) == {
        "playback": "unavailable",  # in its default container
        "playback-aac": "available",
        "recognition": "available",
        "archive": "available",
    }
    found = error(await _convert(client, source["id"], preset="playback"), 422)
    assert (found["code"], found["details"]) == ("preset_unavailable", {"preset": "playback"})
    assert (await _convert(client, source["id"], preset="playback", container="ogg")).status_code == 202
    status = (await client.get("/v1/admin/status", headers=operator_headers())).json()
    assert {tuple(w["encoders"]) for w in status["workers"] if w["encoders"]} == {("aac", "flac", "libopus")}


async def test_a_queued_job_whose_encoder_is_missing_fails_without_blaming_the_file(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), part_name="t.wav")
    resp = await _convert(client, source["id"], preset="playback")  # submitted before any worker checked
    assert _worker(store, encoders=["flac"]).round(threading.Event())
    failed = await _job(client, resp.json()["id"])
    assert (failed["status"], failed["error"]["code"]) == ("failed", "preset_unavailable")
    assert failed["error"]["message"] == MEDIA_REFUSALS["preset_unavailable"]


async def test_the_operator_sees_each_workers_encoders(client: AsyncClient, test_settings) -> None:
    from tests.conftest import operator_headers

    _worker(helpers.store_of(test_settings), encoders=["flac", "libopus"])
    resp = await client.get("/v1/admin/status", headers=operator_headers())
    assert resp.status_code == 200, resp.text
    assert ["flac", "libopus"] in [w["encoders"] for w in resp.json()["workers"]]


# -- usage from samples (added in 0.3.0) ------------------------------------------------------------


async def test_usage_is_the_audio_the_output_holds(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    """Counted in samples: a gap in the input is in the output as silence, so it counts."""
    store = helpers.store_of(test_settings)
    gapped = media_samples.gapped(tmp_path / "g.ts", secs=3, gap_secs=2, fmt="mpegts")  # a five-second timeline
    source = await upload(client, gapped.read_bytes(), part_name="g.ts")
    resp = await _convert(client, source["id"], preset="playback-aac")
    assert _worker(store).round(threading.Event())
    done = await _job(client, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    (used,) = [r for r in _rows(usage_records) if r["kind"] == "conversion"]
    assert used["audio_ms"] == done["result"]["outputs"][0]["duration_ms"]
    assert abs(used["audio_ms"] - 5000) < 250
