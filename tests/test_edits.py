"""Edit jobs end to end: ``POST /v1/edits``, a media worker in this process with the real
ffmpeg, the output as a file, the time map, ``delete_source`` and its receipt, deletion
of the job, webhooks.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from specivo_speech.blob.base import BlobStore
from specivo_speech.core import timemap
from specivo_speech.core.ids import new_id
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import workers
from specivo_speech.store.tables import jobs as jobs_table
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


def _worker(store: BlobStore) -> Worker:
    worker_id = new_id()
    with begin() as conn:
        workers.register(conn, workers.NewWorker(id=worker_id, kind="media", host="node-1", version="0.2.0"))
    queue = QueueConfig(
        pools=("media",), heartbeat_secs=0.05, lease_secs=30, backoff_secs=60, poll_secs=0.01, shutdown_grace_secs=5
    )
    return Worker(worker_id=worker_id, manager=None, blobs=store, config=queue, media_policy=MediaPolicy(threads=1))


async def test_an_edit_past_the_storage_quota_fails_before_it_is_written(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    from specivo_speech.store.repos import tenants

    source = await upload(client, media_samples.video(tmp_path / "a.mp4").read_bytes())
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 500}, output={"preset": "archive"})
    assert resp.status_code == 202, resp.text
    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).values(reserved_bytes=1))  # as if it had looked tiny
        tenants.set_quota(conn, north.id, "storage_gb", 0.0001)
    assert _worker(helpers.store_of(test_settings)).round(threading.Event())
    job = (await client.get(f"/v1/jobs/{resp.json()['id']}", headers=auth_headers())).json()
    assert job["status"] == "failed" and job["error"]["code"] == "quota_exceeded"


async def _edit(client: AsyncClient, file_id: str, *ranges: dict, headers=None, **options: Any):
    body = {"file_id": file_id, "operations": list(ranges), **options}
    return await client.post("/v1/edits", json=body, headers=headers or auth_headers())


async def _get(client: AsyncClient, url: str) -> dict[str, Any]:
    resp = await client.get(url, headers=auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _tone(client: AsyncClient, tmp_path: Path, secs: float = 3.0) -> dict[str, Any]:
    data = media_samples.tone(tmp_path / "t.wav", secs=secs).read_bytes()
    return await upload(client, data, part_name="t.wav")


async def _run(client: AsyncClient, store: BlobStore, job_id: str) -> dict[str, Any]:
    assert _worker(store).round(threading.Event())
    return await _get(client, f"/v1/jobs/{job_id}")


def _rows(table) -> list[dict[str, Any]]:
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


def _file_keys(store: BlobStore, tenant: Tenant) -> list[str]:
    return sorted(i.key for i in store.list(f"t/{tenant.id}/") if "/files/" in i.key)


def _peak_dbfs(path: Path, start_ms: int, end_ms: int) -> float:
    found = subprocess.run(
        [
            "ffmpeg", "-v", "info", "-nostdin", "-i", str(path),
            "-af", f"atrim=start={start_ms / 1000:.3f}:end={end_ms / 1000:.3f},astats=measure_perchannel=none",
            "-f", "null", "-",
        ],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    levels = re.findall(r"Peak level dB: (-?inf|-?[\d.]+)", found.stderr)
    assert levels, found.stderr[-2000:]
    return max(float(v) for v in levels)


# -- the done condition ------------------------------------------------------------------------


async def test_silence_and_cut_come_out_measured_with_a_time_map(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    resp = await _edit(
        client,
        source["id"],
        {"action": "cut", "start_ms": 2000, "end_ms": 2500},
        {"start_ms": 500, "end_ms": 1200},
        output="playback",
        client_ref="call-7",
    )
    assert resp.status_code == 202, resp.text
    job = resp.json()
    assert resp.headers["location"] == f"/v1/jobs/{job['id']}"
    assert (job["type"], job["status"], job["input_file_id"]) == ("edit", "queued", source["id"])
    assert job["request"]["edit"] == {
        "operations": [
            {"action": "cut", "start_ms": 2000, "end_ms": 2500},
            {"action": "silence", "start_ms": 500, "end_ms": 1200},
        ],
        "pad_ms": 0,
        "fade_ms": 20,
        "beep": {"frequency_hz": 1000, "level_db": -18},
        "output": {"preset": "playback", "container": None, "channels": None},
        "stream": 0,
        "delete_source": False,
        "segments": None,
        "retime_transcript_id": None,
    }

    done = await _run(client, store, job["id"])
    assert done["status"] == "succeeded", done["error"]
    result = done["result"]
    (output_id,) = result["output_file_ids"]
    assert result["applied"] == [
        {"action": "silence", "start_ms": 500, "end_ms": 1200},
        {"action": "cut", "start_ms": 2000, "end_ms": 2500},
    ]
    verification = result["verification"]
    assert verification["silence_max_dbfs"] == -80 and verification["expected_duration_ms"] == 2500
    assert abs(verification["decoded_duration_ms"] - 2500) <= 50
    assert (result["source_deleted"], result["deletion_receipt"]) == (False, None)
    assert result["outputs"][0]["codec"] == "opus"

    # the time map: before, inside and after the cut
    mapped = result["time_map"]
    assert (mapped["format"], mapped["identity"], mapped["source_file_id"], mapped["output_file_id"]) == (
        "speech-time-map",
        False,
        source["id"],
        output_id,
    )
    timemap.TimeMap.model_validate(mapped)
    spans = mapped["spans"]
    assert [s["kind"] for s in spans] == ["keep", "silence", "keep", "cut", "keep"]
    assert [timemap.map_time(spans, t) for t in (0, 1000, 1999, 2000, 2200, 2500, 3000)] == [
        0, 1000, 1999, 2000, 2000, 2000, 2500,
    ]  # fmt: skip

    # the output: a file of its own, made from the source, silent where it was silenced
    output = await _get(client, f"/v1/files/{output_id}")
    assert (output["role"], output["derived_from"], output["status"]) == ("edited", source["id"], "ready")
    content = await client.get(f"/v1/files/{output_id}/content", headers=auth_headers())
    path = tmp_path / "out.webm"
    path.write_bytes(content.content)
    assert _peak_dbfs(path, 500 + 60, 1200 - 60) <= -80
    assert _peak_dbfs(path, 1400, 1900) > -40
    assert (await _get(client, f"/v1/files/{source['id']}"))["status"] == "ready"

    (used,) = [r for r in _rows(usage_records) if r["kind"] == "edit"]
    assert used["job_id"] == uuid.UUID(job["id"])
    assert [r["type"] for r in _rows(outbox_events)] == ["job.succeeded"]
    assert len(_file_keys(store, north)) == 2


async def test_a_beep_and_a_clamped_range(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path, secs=2.0)
    resp = await _edit(
        client,
        source["id"],
        {"action": "beep", "start_ms": 200, "end_ms": 900},
        {"start_ms": 1500, "end_ms": 2600},
        output="archive",
        beep={"frequency_hz": 800},
    )
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    assert done["result"]["verification"]["beep_min_tone_share"] >= 0.9
    assert done["result"]["applied"][-1] == {"action": "silence", "start_ms": 1500, "end_ms": 2000}
    assert [(w["code"], w["segments"]) for w in done["warnings"]] == [("range_clamped", 1)]
    assert done["result"]["time_map"]["identity"] is True


# -- refusals ------------------------------------------------------------------------------------


async def test_requests_that_break_a_rule_are_refused(client: AsyncClient, tmp_path: Path) -> None:
    source = await _tone(client, tmp_path, secs=1.0)
    overlap = await _edit(
        client, source["id"], {"start_ms": 0, "end_ms": 500}, {"action": "cut", "start_ms": 400, "end_ms": 600}
    )
    found = error(overlap, 422)
    assert found["code"] == "invalid_ranges" and found["fields"][0]["field"] == "operations[1]"
    assert field_codes(await _edit(client, source["id"], {"start_ms": 500, "end_ms": 500}))
    assert field_codes(await _edit(client, source["id"], {"start_ms": 0, "end_ms": 10}, unknown=1))
    assert field_codes(await _edit(client, source["id"]))  # no operations
    assert field_codes(await _edit(client, source["id"], {"start_ms": 0, "end_ms": 10}, output="mp3"))
    split_output = {"preset": "playback", "channels": "split"}
    split = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 10}, output=split_output)
    assert field_codes(split)
    form = await client.post("/v1/edits", data={"file_id": source["id"]}, headers=auth_headers())
    assert form.status_code == 415
    missing = await _edit(client, str(uuid.uuid4()), {"start_ms": 0, "end_ms": 10})
    assert missing.status_code == 404
    other = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 10}, headers=other_headers())
    assert other.status_code == 404


async def test_a_range_after_the_end_fails_the_job(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path, secs=1.0)
    resp = await _edit(client, source["id"], {"start_ms": 1500, "end_ms": 1700}, output="archive")
    assert resp.status_code == 202, resp.text
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "failed" and done["error"]["code"] == "range_out_of_bounds"


async def test_ranges_are_checked_against_a_probed_file_at_once(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path, secs=1.0)
    first = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 300}, output="archive")
    assert (await _run(client, store, first.json()["id"]))["status"] == "succeeded"
    after = await _edit(client, source["id"], {"start_ms": 1500, "end_ms": 1700}, output="archive")
    found = error(after, 422)
    assert found["code"] == "invalid_ranges" and found["fields"][0]["field"] == "operations[0].start_ms"
    assert field_codes(await _edit(client, source["id"], {"start_ms": 0, "end_ms": 300}, stream=1))


async def test_a_range_too_short_for_the_output_codec(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path, secs=1.0)
    # An explicit lossy preset: refused at once.
    found = error(await _edit(client, source["id"], {"start_ms": 100, "end_ms": 200}, output="playback"), 422)
    assert found["code"] == "invalid_ranges"
    assert (await _edit(client, source["id"], {"start_ms": 100, "end_ms": 200}, output="archive")).status_code == 202
    # `same` of an Opus file not probed yet: the worker finds out.
    opus = tmp_path / "voice.webm"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=1",
         "-c:a", "libopus", str(opus)],
        check=True, capture_output=True,
    )  # fmt: skip
    voice = await upload(client, opus.read_bytes(), part_name="voice.webm")
    resp = await _edit(client, voice["id"], {"start_ms": 100, "end_ms": 200})
    assert resp.status_code == 202, resp.text
    # the archive edit queued above runs first
    assert _worker(store).round(threading.Event())
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "failed" and done["error"]["code"] == "range_too_short"


# -- delete_source and receipts --------------------------------------------------------------------


async def test_delete_source_deletes_the_input_with_a_receipt(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 1000}, delete_source=True, output="archive")
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    result = done["result"]
    receipt = result["deletion_receipt"]
    assert result["source_deleted"] is True
    # As the job succeeded; the blobs go right after the commit.
    assert (receipt["cause"], receipt["file_ids"], receipt["blobs"], receipt["completed_at"]) == (
        "delete_source",
        [source["id"]],
        1,
        None,
    )
    assert receipt["job_id"] == done["id"] and receipt["key_id"]
    stored = await _get(client, f"/v1/deletion-receipts/{receipt['id']}")
    assert stored["file_ids"] == [source["id"]] and stored["completed_at"] and stored["blobs_removed"] == 1
    gone = await _get(client, f"/v1/files/{source['id']}")
    assert gone["status"] == "deleted" and gone["filename"] is None
    (output_id,) = result["output_file_ids"]
    assert (await _get(client, f"/v1/files/{output_id}"))["status"] == "ready"
    assert len(_file_keys(store, north)) == 1
    assert (await client.get(f"/v1/deletion-receipts/{receipt['id']}", headers=other_headers())).status_code == 404
    assert (await client.get(f"/v1/deletion-receipts/{uuid.uuid4()}", headers=auth_headers())).status_code == 404


async def test_delete_source_keeps_a_source_another_job_reads(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 1000}, delete_source=True, output="archive")
    other = await client.post(
        "/v1/conversions", json={"file_id": source["id"], "preset": "archive"}, headers=auth_headers()
    )
    assert other.status_code == 202, other.text
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    assert (done["result"]["source_deleted"], done["result"]["deletion_receipt"]) == (False, None)
    assert [w["code"] for w in done["warnings"]] == ["source_in_use"]
    assert (await _get(client, f"/v1/files/{source['id']}"))["status"] == "ready"


async def test_deleting_the_job_deletes_its_output_but_never_its_input(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 1000}, output="archive")
    done = await _run(client, store, resp.json()["id"])
    (output_id,) = done["result"]["output_file_ids"]
    deleted = await client.delete(f"/v1/jobs/{done['id']}", headers=auth_headers())
    assert deleted.status_code == 204
    receipt = await _get(client, f"/v1/deletion-receipts/{deleted.headers['deletion-receipt']}")
    assert (receipt["cause"], receipt["file_ids"], receipt["job_id"]) == ("job_delete", [output_id], done["id"])
    assert (await _get(client, f"/v1/files/{output_id}"))["status"] == "deleted"
    assert (await _get(client, f"/v1/files/{source['id']}"))["status"] == "ready"
    assert len(_file_keys(store, north)) == 1


async def test_deleting_the_source_keeps_its_edited_output(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    """An edit's output holds other audio than its source: it stays."""
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 1000}, output="archive")
    (output_id,) = (await _run(client, store, resp.json()["id"]))["result"]["output_file_ids"]
    deleted = await client.delete(f"/v1/files/{source['id']}", headers=auth_headers())
    assert deleted.status_code == 204 and deleted.headers["deletion-receipt"]
    assert (await _get(client, f"/v1/files/{output_id}"))["status"] == "ready"
    again = await client.delete(f"/v1/files/{source['id']}", headers=auth_headers())
    assert again.status_code == 204 and "deletion-receipt" not in again.headers


# -- webhooks ----------------------------------------------------------------------------------


@pytest.fixture
def receiver():
    with running_receiver() as r:
        yield r


async def test_a_receiver_gets_job_succeeded_and_job_failed_for_edits(
    client: AsyncClient, receiver: Receiver, test_settings, tmp_path: Path
) -> None:
    endpoint = await register(client, receiver.url)
    store = helpers.store_of(test_settings)
    good = await _tone(client, tmp_path)
    bad = await upload(client, b"not media at all", part_name="x.mp3")
    ok = (await _edit(client, good["id"], {"start_ms": 0, "end_ms": 500}, output="archive")).json()["id"]
    failed = (await _edit(client, bad["id"], {"start_ms": 0, "end_ms": 500})).json()["id"]
    assert _worker(store).round(threading.Event()) and _worker(store).round(threading.Event())

    assert dispatch.fan_out() == 2
    assert [o.ok for o in dispatch.deliver_due(config())] == [True, True]
    events = {}
    for request in receiver.received:
        signing.verify(endpoint["secret"], request.body, request.headers, now=int(time.time()))
        body = json.loads(request.body)
        events[body["data"]["job"]["id"]] = body
    assert events[ok]["type"] == "job.succeeded" and events[ok]["data"]["job"]["type"] == "edit"
    assert events[ok]["data"]["job"]["result"]["output_file_ids"]
    assert events[failed]["type"] == "job.failed"
    assert events[failed]["data"]["job"]["error"]["code"] == "unsupported_input"


async def test_delete_source_is_refused_for_a_file_made_from_another(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    """Deleting a copy would leave its upload holding the audio."""
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    converted = await client.post(
        "/v1/conversions", json={"file_id": source["id"], "preset": "archive"}, headers=auth_headers()
    )
    (copy_id,) = (await _run(client, store, converted.json()["id"]))["result"]["output_file_ids"]
    refused = await _edit(client, copy_id, {"start_ms": 0, "end_ms": 500}, delete_source=True)
    assert [field for _, field, _ in field_codes(refused)] == ["delete_source"]
    assert (await _edit(client, copy_id, {"start_ms": 0, "end_ms": 500}, output="archive")).status_code == 202


async def test_a_retry_spelled_differently_is_the_same_request(client: AsyncClient, tmp_path: Path) -> None:
    source = await _tone(client, tmp_path)
    headers = {**auth_headers(), "Idempotency-Key": "edit-call-7"}
    first = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 500}, headers=headers)
    again = await _edit(
        client,
        source["id"],
        {"action": "silence", "start_ms": 0, "end_ms": 500},
        headers=headers,
        output={"preset": "same"},
        beep={"frequency_hz": 1000, "level_db": -18},
        fade_ms=20,
    )
    assert (first.status_code, again.status_code) == (202, 202), again.text
    assert again.headers["idempotency-replayed"] == "true" and again.json()["id"] == first.json()["id"]
    other = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 600}, headers=headers)
    assert error(other, 409)["code"] == "idempotency_key_reused"


async def test_source_retention_keeps_the_clients_conversions(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """A job's ``delete_on_success`` takes the recognition audio along, never a
    conversion; ``DELETE /v1/files`` takes both."""
    from specivo_speech.store.repos import deletions

    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    converted = await client.post(
        "/v1/conversions", json={"file_id": source["id"], "preset": "archive"}, headers=auth_headers()
    )
    (copy_id,) = (await _run(client, store, converted.json()["id"]))["result"]["output_file_ids"]
    with begin(north.context) as conn:
        deletion = deletions.delete_files(conn, north.context, [uuid.UUID(source["id"])], deletions.Asked("retention"))
    assert deletion.file_ids == [uuid.UUID(source["id"])]
    assert (await _get(client, f"/v1/files/{copy_id}"))["status"] == "ready"


async def test_an_output_preset_the_media_workers_cannot_write_is_refused(client: AsyncClient, tmp_path: Path) -> None:
    source = await _tone(client, tmp_path, secs=1.0)
    with begin() as conn:  # a media worker whose ffmpeg has no libopus
        workers.register(
            conn,
            workers.NewWorker(
                id=new_id(), kind="media", host="node-1", version="0.3.0", pool="media", encoders=["flac"]
            ),
        )
    found = error(await _edit(client, source["id"], {"start_ms": 0, "end_ms": 200}, output="playback"), 422)
    assert (found["code"], found["details"]) == ("preset_unavailable", {"preset": "playback"})
    assert (await _edit(client, source["id"], {"start_ms": 0, "end_ms": 200}, output="archive")).status_code == 202


# -- the finishing paths -------------------------------------------------------------------------


def _receipts() -> list[dict[str, Any]]:
    from specivo_speech.store.tables import deletion_receipts

    return _rows(deletion_receipts)


async def test_a_lost_claim_stores_nothing_and_deletes_nothing(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim is gone when the job would succeed (another worker took it): the finishing
    transaction rolls back whole, the output's blob is removed, and ``delete_source``
    deletes nothing."""
    from specivo_speech.workers import edit_job

    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    monkeypatch.setattr(edit_job.jobs, "succeed", lambda *a, **kw: False)
    before = _file_keys(store, north)
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 1000}, delete_source=True, output="archive")
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] != "succeeded" and done["result"] is None
    assert _file_keys(store, north) == before, "the output's blob is removed"
    assert (await _get(client, f"/v1/files/{source['id']}"))["status"] == "ready"
    listed = await client.get("/v1/files", params={"role": "edited"}, headers=auth_headers())
    assert listed.json()["data"] == []
    assert _receipts() == []
    assert [r for r in _rows(usage_records) if r["kind"] == "edit"] == []
    assert [r for r in _rows(outbox_events) if r["event_type"] == "job.succeeded"] == []


async def test_a_source_deleted_while_it_is_edited_keeps_no_output(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The input is deleted (``DELETE /v1/files``, retention) after the worker read it: the
    job fails with ``source_missing`` and keeps no output, not even its blob."""
    from specivo_speech.store.repos import files
    from specivo_speech.workers import edit_job

    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    real = edit_job.edit

    def deleted_meanwhile(*args, **kwargs):
        done = real(*args, **kwargs)
        with begin() as conn:
            files.mark_deleted(conn, north.context, uuid.UUID(source["id"]))
        return done

    monkeypatch.setattr(edit_job, "edit", deleted_meanwhile)
    before = _file_keys(store, north)
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 1000}, delete_source=True, output="archive")
    done = await _run(client, store, resp.json()["id"])
    assert (done["status"], done["error"]["code"]) == ("failed", "source_missing")
    assert _file_keys(store, north) == before
    listed = await client.get("/v1/files", params={"role": "edited"}, headers=auth_headers())
    assert listed.json()["data"] == []
    assert _receipts() == []


# -- the time map route ---------------------------------------------------------------------------


async def _done(client: AsyncClient, store: BlobStore, resp) -> dict[str, Any]:
    assert resp.status_code == 202, resp.text
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    return done


async def test_the_time_map_of_an_edit_and_of_a_chain_of_edits(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    converted = await _done(client, store, await client.post(
        "/v1/conversions", json={"file_id": source["id"], "preset": "archive"}, headers=auth_headers()
    ))  # fmt: skip
    (archive,) = converted["result"]["output_file_ids"]
    first = await _done(
        client,
        store,
        await _edit(client, archive, {"action": "cut", "start_ms": 500, "end_ms": 1000}, output="archive"),
    )
    (middle,) = first["result"]["output_file_ids"]
    queued = await _edit(
        client, middle, {"start_ms": 200, "end_ms": 400}, {"action": "cut", "start_ms": 1500, "end_ms": 1700},
        output="archive",
    )  # fmt: skip
    url = f"/v1/edits/{queued.json()['id']}/time-map"
    assert error(await client.get(url, headers=auth_headers()), 409)["code"] == "job_active"
    second = await _done(client, store, queued)

    own = await _get(client, url)
    assert own == second["result"]["time_map"] | {"job_ids": None}
    assert await _get(client, f"{url}?relative_to={middle}") == own

    composed = await _get(client, f"{url}?relative_to={source['id']}")
    assert composed["job_ids"] == [converted["id"], first["id"], second["id"]]
    assert (composed["source_file_id"], composed["output_file_id"], composed["job_id"]) == (
        source["id"],
        second["result"]["output_file_ids"][0],
        second["id"],
    )
    assert composed["identity"] is False and composed["source_duration_ms"] == 3000
    timemap.TimeMap.model_validate(composed)
    # source 0..500 kept; 500..1000 cut by the first edit; 200..400 of its output (= source 200..400) silenced;
    # 1500..1700 of the middle file (= source 2000..2200) cut by the second.
    spans = composed["spans"]
    assert [timemap.map_time(spans, t) for t in (100, 300, 700, 1200, 2100, 2500, 3000)] == [
        100, 300, 500, 700, 1500, 1800, 2300,
    ]  # fmt: skip
    from_archive = await _get(client, f"{url}?relative_to={archive}")
    assert from_archive["job_ids"] == [first["id"], second["id"]]

    unknown = await client.get(f"{url}?relative_to={uuid.uuid4()}", headers=auth_headers())
    assert field_codes(unknown) == [("query", "relative_to", "invalid_value")]
    assert (await client.get(f"{url}?relative_to=x", headers=auth_headers())).status_code == 422
    assert (await client.get(f"{url}?other=1", headers=auth_headers())).status_code == 422
    assert (await client.get(url, headers=other_headers())).status_code == 404
    assert (await client.get(f"/v1/edits/{converted['id']}/time-map", headers=auth_headers())).status_code == 404
    assert (await client.get(f"/v1/edits/{uuid.uuid4()}/time-map", headers=auth_headers())).status_code == 404


async def test_a_deleted_job_ends_the_chain(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    first = await _done(client, store, await _edit(client, source["id"], {"start_ms": 0, "end_ms": 500}))
    (middle,) = first["result"]["output_file_ids"]
    second = await _done(client, store, await _edit(client, middle, {"start_ms": 1000, "end_ms": 1500}))
    url = f"/v1/edits/{second['id']}/time-map?relative_to={source['id']}"
    assert (await _get(client, url))["job_ids"] == [first["id"], second["id"]]
    assert (await client.delete(f"/v1/jobs/{first['id']}", headers=auth_headers())).status_code == 204
    assert field_codes(await client.get(url, headers=auth_headers())) == [("query", "relative_to", "invalid_value")]


# -- operations by transcript segment -------------------------------------------------------------


async def _transcript(client: AsyncClient, test_settings, file_id: str, *times: tuple[int, int]) -> str:
    """A transcript of the file with one segment per (start, end), as a worker stores it."""
    from specivo_speech.stages.types import RecSegment
    from tests.v1 import transcribe

    resp = await transcribe(client, file_id)
    assert resp.status_code == 202, resp.text
    segments = [
        RecSegment(chunk_index=0, start_ms=start, end_ms=end, text=" Hello there.", text_raw="hello there",
                   language="en")
        for start, end in times
    ]  # fmt: skip
    return str(helpers.succeed(helpers.claim(), helpers.store_of(test_settings), segments))


async def test_segments_of_a_transcript_become_ranges(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await _tone(client, tmp_path)
    transcript_id = await _transcript(client, test_settings, source["id"], (500, 1200), (2000, 2400))
    resp = await _edit(
        client,
        source["id"],
        {"action": "cut", "transcript_id": transcript_id, "segment_ids": [1]},
        {"start_ms": 100, "end_ms": 300},
        {"transcript_id": transcript_id, "segment_ids": [0, 0]},
        output="archive",
    )
    assert resp.status_code == 202, resp.text
    stored = resp.json()["request"]["edit"]
    assert stored["operations"] == [
        {"action": "silence", "start_ms": 100, "end_ms": 300},
        {"action": "cut", "start_ms": 2000, "end_ms": 2400},
        {"action": "silence", "start_ms": 500, "end_ms": 1200},
    ]
    assert stored["segments"] == [
        {"action": "cut", "transcript_id": transcript_id, "segment_ids": [1]},
        {"action": "silence", "transcript_id": transcript_id, "segment_ids": [0]},
    ]
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    assert done["result"]["applied"] == [
        {"action": "silence", "start_ms": 100, "end_ms": 300},
        {"action": "silence", "start_ms": 500, "end_ms": 1200},
        {"action": "cut", "start_ms": 2000, "end_ms": 2400},
    ]
    assert "Hello" not in json.dumps(done)


async def test_segment_operations_that_cannot_be_resolved_are_refused(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    source = await _tone(client, tmp_path)
    transcript_id = await _transcript(client, test_settings, source["id"], (500, 1200))
    other = await upload(client, media_samples.tone(tmp_path / "o.wav", secs=2).read_bytes(), part_name="o.wav")
    elsewhere = await _transcript(client, test_settings, other["id"], (100, 200))

    async def refused(*operations: dict) -> list[tuple[str, str, str]]:
        return field_codes(await _edit(client, source["id"], *operations))

    unknown = {"transcript_id": str(uuid.uuid4()), "segment_ids": [0]}
    assert await refused(unknown) == [("body", "operations[0].transcript_id", "invalid_value")]
    assert await refused({"transcript_id": transcript_id, "segment_ids": [3]}) == [
        ("body", "operations[0].segment_ids", "invalid_value")
    ]
    assert await refused({"start_ms": 0, "end_ms": 10}, {"transcript_id": elsewhere, "segment_ids": [0]}) == [
        ("body", "operations[1].transcript_id", "invalid_value")
    ]
    assert await refused({"transcript_id": transcript_id, "segment_ids": [0], "start_ms": 0}) == [
        ("body", "operations[0]", "invalid_value")
    ]
    assert await refused({"segment_ids": [0]}) == [("body", "operations[0].transcript_id", "invalid_value")]
    assert ("body", "operations.0.segment_ids.0", "out_of_range") in await refused(
        {"transcript_id": transcript_id, "segment_ids": [-1]}
    )
    overlap = await _edit(
        client, source["id"], {"action": "cut", "start_ms": 1000, "end_ms": 1500},
        {"transcript_id": transcript_id, "segment_ids": [0]},
    )  # fmt: skip
    found = error(overlap, 422)
    assert found["code"] == "invalid_ranges"
    # The later range is named; the message names the segment range it overlaps.
    assert [(f["field"], f["message"]) for f in found["fields"]] == [
        ("operations[0]", "Overlaps operations[1].segment_ids (silence).")
    ]
    assert (await client.delete(f"/v1/transcripts/{transcript_id}", headers=auth_headers())).status_code == 204
    assert await refused({"transcript_id": transcript_id, "segment_ids": [0]}) == [
        ("body", "operations[0].transcript_id", "invalid_value")
    ]


async def test_segment_operations_of_another_tenant_or_file_and_their_limits(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    source = await _tone(client, tmp_path)
    transcript_id = await _transcript(client, test_settings, source["id"], (500, 1200))
    theirs = await upload(client, media_samples.tone(tmp_path / "x.wav").read_bytes(), headers=other_headers())
    # Another tenant's edit naming this tenant's transcript: as unknown.
    resp = await _edit(
        client, theirs["id"], {"transcript_id": transcript_id, "segment_ids": [0]}, headers=other_headers()
    )
    assert field_codes(resp) == [("body", "operations[0].transcript_id", "invalid_value")]
    # An unknown file is 404 before any transcript is read.
    missing = await _edit(client, str(uuid.uuid4()), {"transcript_id": transcript_id, "segment_ids": [0]})
    assert missing.status_code == 404
    # 1000 ranges at most once the segments are resolved: 999 ranges and two segments are 1001.
    two = await _transcript(client, test_settings, source["id"], (500, 600), (700, 800))
    many = [{"start_ms": 2000 + i, "end_ms": 2001 + i} for i in range(999)]
    over = await _edit(client, source["id"], *many, {"transcript_id": two, "segment_ids": [0, 1]})
    assert field_codes(over) == [("body", "operations", "invalid_value")]
    fits = await _edit(client, source["id"], *many, {"transcript_id": two, "segment_ids": [1]})
    assert fits.status_code == 202, fits.text


async def test_a_segment_edit_is_idempotent_on_what_it_names(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    source = await _tone(client, tmp_path)
    transcript_id = await _transcript(client, test_settings, source["id"], (500, 1200), (2000, 2400))
    headers = {**auth_headers(), "Idempotency-Key": "segments-1"}
    first = await _edit(client, source["id"], {"transcript_id": transcript_id, "segment_ids": [0]}, headers=headers)
    again = await _edit(client, source["id"], {"transcript_id": transcript_id, "segment_ids": [0]}, headers=headers)
    assert first.status_code == 202 and again.json()["id"] == first.json()["id"]
    other = await _edit(client, source["id"], {"transcript_id": transcript_id, "segment_ids": [1]}, headers=headers)
    assert error(other, 409)["code"] == "idempotency_key_reused"


async def test_a_cancelled_edit_has_no_time_map(client: AsyncClient, tmp_path: Path) -> None:
    source = await _tone(client, tmp_path)
    resp = await _edit(client, source["id"], {"start_ms": 0, "end_ms": 500})
    job_id = resp.json()["id"]
    assert (await client.post(f"/v1/jobs/{job_id}/cancel", headers=auth_headers())).status_code in (200, 202)
    assert error(await client.get(f"/v1/edits/{job_id}/time-map", headers=auth_headers()), 404)["code"] == "not_found"
