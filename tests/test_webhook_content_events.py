"""``transcript.deleted`` on every way a transcript goes, once each and without its text; a
file's own opt-out of ``file.expiring``; and a job's endpoint with a key that may not manage
webhooks."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from specivo_speech.blob import keys as blob_keys
from specivo_speech.core import keys
from specivo_speech.core.settings import RetentionSettings
from specivo_speech.housekeeper import notices
from specivo_speech.housekeeper.retention import RetentionSweeper
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import clock, deletions, tenants
from specivo_speech.store.tables import deletion_receipts, files, jobs, outbox_events, transcripts
from specivo_speech.webhooks import dispatch
from tests import helpers, v1
from tests.conftest import Tenant, auth_headers, other_headers, store_key
from tests.webhook_receiver import Receiver, running_receiver
from tests.webhooks_kit import config, local_settings, register

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

RECEIVER = "http://127.0.0.1:9/hooks"  # loopback is allowed in these settings; nothing listens
PAST = datetime(2000, 1, 1, tzinfo=UTC)
GONE = "transcript.deleted"


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


async def _transcribed(client: AsyncClient, test_settings, **options: Any) -> tuple[str, str]:
    """(job id, transcript id) of a succeeded transcription."""
    job = await v1.create_job(client, **options)
    transcript_id = helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    return job["id"], str(transcript_id)


def _events(event_type: str = GONE) -> list[dict[str, Any]]:
    with guard.unguarded(), begin() as conn:
        stmt = select(outbox_events).where(outbox_events.c.type == event_type).order_by(outbox_events.c.id)
        return [dict(r) for r in conn.execute(stmt).mappings()]


def _receipt(receipt_id: str) -> dict[str, Any]:
    with guard.unguarded(), begin() as conn:
        stmt = select(deletion_receipts).where(deletion_receipts.c.id == uuid.UUID(receipt_id))
        return dict(conn.execute(stmt).mappings().one())


def _transcript_blobs(test_settings, tenant: Tenant) -> set[str]:
    found = {b.key for b in helpers.store_of(test_settings).list(blob_keys.tenant_prefix(tenant.context))}
    return {key for key in found if "transcript" in key}


def _expire(table: Any, row_id: str) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(update(table).where(table.c.id == uuid.UUID(row_id)).values(expires_at=PAST))


def _sweep(test_settings) -> Any:
    limits = RetentionSettings().retention_limits()
    report = RetentionSweeper(helpers.store_of(test_settings), limits, batch=50).run_once()
    assert report.failed_steps == []
    return report


async def _delete(client: AsyncClient, path: str) -> str | None:
    resp = await client.delete(path, headers=auth_headers())
    assert resp.status_code == 204, resp.text
    return resp.headers.get("deletion-receipt")


def _one_event(job_id: str, transcript_id: str, cause: str) -> dict[str, Any]:
    """The one ``transcript.deleted`` there is: exactly these ids, times and the cause."""
    [event] = _events()
    assert event["subject_id"] == uuid.UUID(transcript_id)
    data = event["payload"]["transcript"]
    assert event["payload"] == {
        "transcript": {
            "id": transcript_id,
            "job_id": job_id,
            "cause": cause,
            "deleted_at": data["deleted_at"],
            "receipt_id": data["receipt_id"],
        }
    }
    assert data["deleted_at"].endswith("Z") and _receipt(data["receipt_id"])["transcript_ids"] == [transcript_id]
    return event


# -- every way a transcript goes -----------------------------------------------------------


async def test_deleted_by_a_client(client, test_settings):
    job_id, transcript_id = await _transcribed(client, test_settings)
    receipt_id = await _delete(client, f"/v1/transcripts/{transcript_id}")
    event = _one_event(job_id, transcript_id, "api")
    assert event["payload"]["transcript"]["receipt_id"] == receipt_id
    await _delete(client, f"/v1/transcripts/{transcript_id}")  # again: nothing was live
    await _delete(client, f"/v1/jobs/{job_id}")  # and its job: told already
    assert len(_events()) == 1 and len(_events("job.deleted")) == 1


async def test_deleted_at_its_expiry(client, test_settings):
    job_id, transcript_id = await _transcribed(client, test_settings)
    _expire(transcripts, transcript_id)
    assert _sweep(test_settings).transcripts == 1
    _one_event(job_id, transcript_id, "expiry")
    _expire(jobs, job_id)  # its job's record goes later: one job.deleted, no second one for it
    assert _sweep(test_settings).jobs == 1
    assert len(_events()) == 1 and len(_events("job.deleted")) == 1


async def test_deleted_with_its_job(client, test_settings, north: Tenant):
    """As ``file.deleted`` for a job's outputs: cause ``job_delete``, on a receipt that counts
    its content; the answer names the job's own receipt, as before."""
    job_id, transcript_id = await _transcribed(client, test_settings)
    assert len(_transcript_blobs(test_settings, north)) == 1
    receipt_id = await _delete(client, f"/v1/jobs/{job_id}")
    event = _one_event(job_id, transcript_id, "job_delete")
    own = _receipt(event["payload"]["transcript"]["receipt_id"])
    assert (own["cause"], str(own["job_id"]), own["job_ids"]) == ("job_delete", job_id, [])
    assert (own["blobs"], own["blobs_removed"]) == (1, 1) and own["completed_at"] is not None
    assert receipt_id is not None
    assert (_receipt(receipt_id)["cause"], _receipt(receipt_id)["job_ids"]) == ("api", [job_id])
    [job_event] = _events("job.deleted")
    assert job_event["payload"]["job"]["receipt_id"] == receipt_id
    assert event["id"] < job_event["id"]
    with guard.unguarded(), begin() as conn:
        assert conn.execute(select(transcripts.c.id)).first() is None
    assert _transcript_blobs(test_settings, north) == set()


async def test_a_refused_job_deletion_keeps_the_transcript(client, test_settings, monkeypatch):
    from specivo_speech.api.v1.services import jobs as service

    job_id, transcript_id = await _transcribed(client, test_settings)
    monkeypatch.setattr(service.jobs, "delete", lambda *args: False)  # opened again meanwhile
    v1.error(await client.delete(f"/v1/jobs/{job_id}", headers=auth_headers()), 409)
    assert _events() == []
    resp = await client.get(f"/v1/jobs/{job_id}/transcript", headers=auth_headers())
    assert resp.status_code == 200


async def test_deleting_the_file_leaves_the_transcript(client, test_settings):
    job = await v1.create_job(client)
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    await _delete(client, f"/v1/files/{job['input_file_id']}")
    assert _events() == [] and len(_events("file.deleted")) == 1
    assert (await client.get(f"/v1/jobs/{job['id']}/transcript", headers=auth_headers())).status_code == 200


async def test_a_tenant_purge_sends_none_like_its_siblings(client, receiver, test_settings, north: Tenant):
    everything = [GONE, "job.deleted", "file.deleted"]
    await register(client, receiver.url, events=everything)
    await _transcribed(client, test_settings)
    with begin() as conn:
        tenants.mark_deleting(conn, north.id)
    assert _sweep(test_settings).tenants_purged == 1
    dispatch.fan_out()
    dispatch.deliver_due(config())
    assert receiver.received == [] and [_events(e) for e in everything] == [[], [], []]


async def test_two_deletions_at_once_tell_it_once(client, test_settings, north: Tenant):
    """The transcript's own deletion and its expiry: one of them finds it live."""
    for _ in range(4):
        _job_id, transcript_id = await _transcribed(client, test_settings)
        _expire(transcripts, transcript_id)
        start = threading.Barrier(2)

        def run(cause: str, ids: list[uuid.UUID], start: threading.Barrier = start) -> None:
            start.wait()
            with begin(north.context) as conn:
                deletions.delete_transcripts(conn, north.context, ids, deletions.Asked(cause))

        threads = [threading.Thread(target=run, args=(c, [uuid.UUID(transcript_id)])) for c in ("api", "expiry")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    assert len(_events()) == 4


# -- who gets it ---------------------------------------------------------------------------


def _deliver(receiver: Receiver) -> list[tuple[str, dict[str, Any]]]:
    dispatch.fan_out()
    dispatch.deliver_due(config())
    return [(r.path, json.loads(r.body)) for r in receiver.received]


async def test_only_endpoints_that_asked_get_it(client, receiver, test_settings):
    before = ["job.succeeded", "job.failed", "job.cancelled", "job.deleted", "file.expiring", "file.deleted"]
    await register(client, receiver.url, events=before)
    asked = await register(client, receiver.url.replace("/speech", "/asked"), events=[GONE])
    assert asked["events"] == [GONE]
    job_id, transcript_id = await _transcribed(client, test_settings)
    await _delete(client, f"/v1/transcripts/{transcript_id}")
    got = [(path, body["type"]) for path, body in _deliver(receiver)]
    assert sorted(got) == [("/hooks/asked", GONE), ("/hooks/speech", "job.succeeded")]
    sent = next(r.body.decode() for r in receiver.received if r.path == "/hooks/asked")
    assert set(json.loads(sent)["data"]["transcript"]) == {"id", "job_id", "cause", "deleted_at", "receipt_id"}

    params = {"transcript_id": transcript_id}
    resp = await client.get("/v1/webhook-deliveries", params=params, headers=auth_headers())
    [delivery] = resp.json()["data"]
    assert (delivery["transcript_id"], delivery["job_id"], delivery["file_id"]) == (transcript_id, None, None)
    for other in ("job_id", "file_id"):
        both = await client.get("/v1/webhook-deliveries", params={**params, other: job_id}, headers=auth_headers())
        assert v1.error(both, 400)["code"] == "bad_request"


@pytest.mark.parametrize("way", ["transcript", "job", "expiry"])
async def test_it_goes_to_the_endpoint_its_job_named(client, receiver, test_settings, way):
    named = await register(client, receiver.url, events=[GONE])
    await register(client, receiver.url.replace("/speech", "/other"), events=[GONE])
    job_id, transcript_id = await _transcribed(client, test_settings, webhook_endpoint_id=named["id"])
    if way == "expiry":
        _expire(transcripts, transcript_id)
        _sweep(test_settings)
    else:
        await _delete(client, f"/v1/transcripts/{transcript_id}" if way == "transcript" else f"/v1/jobs/{job_id}")
    [(path, body)] = _deliver(receiver)
    assert path == "/hooks/speech" and body["data"]["transcript"]["id"] == transcript_id


# -- a file's own opt-out of file.expiring -------------------------------------------------


def _expires_soon(*file_ids: str) -> None:
    with guard.unguarded(), begin() as conn:
        soon = clock.now(conn) + timedelta(hours=1)
        for file_id in file_ids:
            conn.execute(update(files).where(files.c.id == uuid.UUID(file_id)).values(expires_at=soon))


def _notify() -> int:
    written, failed = notices.notify_expiring(24 * 3600, 50, lambda: False)
    assert failed == 0
    return written


async def test_a_file_can_go_without_a_notice(client, test_settings):
    await register(client, RECEIVER, events=["file.expiring", "file.deleted"])
    quiet = await v1.upload(client, notify_before_expiry="false")
    told = await v1.upload(client, notify_before_expiry="true")
    usual = await v1.upload(client)
    assert [f["notify_before_expiry"] for f in (quiet, told, usual)] == [False, True, True]
    shown = await client.get(f"/v1/files/{quiet['id']}", headers=auth_headers())
    assert shown.json()["notify_before_expiry"] is False
    _expires_soon(quiet["id"], told["id"], usual["id"])
    assert _notify() == 2 and _notify() == 0
    assert {str(e["subject_id"]) for e in _events("file.expiring")} == {told["id"], usual["id"]}
    _expire(files, quiet["id"])  # its other events are as for any file
    _sweep(test_settings)
    assert [str(e["subject_id"]) for e in _events("file.deleted")] == [quiet["id"]]


async def test_a_job_on_the_file_does_not_bring_the_notice_back(client, test_settings):
    await register(client, RECEIVER, events=["file.expiring"])
    quiet = await v1.upload(client, notify_before_expiry="false")
    assert (await v1.transcribe(client, quiet["id"])).status_code == 202
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    _expires_soon(quiet["id"])
    assert _notify() == 0


async def test_the_option_is_a_boolean(client):
    resp = await client.post(
        "/v1/files",
        data={"notify_before_expiry": "maybe"},
        files={"file": ("a.mp3", b"spoken words", "audio/mpeg")},
        headers=auth_headers(),
    )
    assert v1.field_codes(resp) == [("form", "notify_before_expiry", "invalid_type")]


async def test_the_option_is_part_of_an_idempotent_request(client):
    async def post(key: str, **form: str):
        return await client.post(
            "/v1/files",
            data=form,
            files={"file": ("a.mp3", b"spoken words", "audio/mpeg")},
            headers={**auth_headers(), "Idempotency-Key": key},
        )

    first = await post("with-the-option-0001", notify_before_expiry="false")
    again = await post("with-the-option-0001", notify_before_expiry="false")
    assert again.json()["id"] == first.json()["id"]
    assert v1.error(await post("with-the-option-0001"), 409)["code"] == "idempotency_key_reused"


def test_a_request_without_the_option_keeps_its_fingerprint():
    """The hash of a request sent before the option existed, so a retry across an upgrade is
    still a replay."""
    from specivo_speech.api.v1.idempotency import fingerprint
    from specivo_speech.api.v1.services.files import FileFields

    plain = {"filename": "a.mp3", "client_ref": None, "metadata": None, "bytes": 3, "sha256": "ab"}
    assert FileFields("a.mp3", None, None).fingerprint(3, "ab") == fingerprint("files.create", plain)
    quiet = FileFields("a.mp3", None, None, notify_before_expiry=False).fingerprint(3, "ab")
    assert quiet == fingerprint("files.create", {**plain, "notify_before_expiry": False})


# -- a job's endpoint and the key's scopes -------------------------------------------------


async def test_a_job_key_names_its_own_tenants_endpoints_only(client, receiver, test_settings, north: Tenant):
    """A key without ``webhooks`` may name an endpoint on a job (it needs the id), never
    another tenant's, and still cannot read or change endpoints."""
    key = keys.KEY_PREFIX + "north-batch-key-for-the-api-tests-0001"
    store_key(north, key, ["read", "batch"], name="jobs only")
    headers = {"Authorization": f"Bearer {key}"}
    mine = await register(client, receiver.url)
    theirs = await register(client, receiver.url, headers=other_headers())
    file = await v1.upload(client, headers=headers)
    resp = await v1.transcribe(client, file["id"], headers=headers, webhook_endpoint_id=mine["id"])
    assert resp.status_code == 202 and resp.json()["webhook_endpoint_id"] == mine["id"]
    for path, body in (
        ("/v1/transcriptions", {"file_id": file["id"]}),
        ("/v1/conversions", {"file_id": file["id"], "preset": "archive"}),
        ("/v1/edits", {"file_id": file["id"], "operations": [{"start_ms": 0, "end_ms": 500}]}),
    ):
        for unknown in (theirs["id"], str(uuid.uuid4())):  # told apart from no other id
            refused = await client.post(path, json={**body, "webhook_endpoint_id": unknown}, headers=headers)
            assert v1.field_codes(refused) == [("body", "webhook_endpoint_id", "invalid_value")], (path, refused.text)
    for path in ("/v1/webhook-endpoints", f"/v1/webhook-endpoints/{mine['id']}", "/v1/webhook-deliveries"):
        assert v1.error(await client.get(path, headers=headers), 403)["code"] == "insufficient_scope"
