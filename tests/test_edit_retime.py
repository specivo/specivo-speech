"""``POST /v1/edits`` with ``retime_transcript_id``, end to end: the new transcript, what the
job and its events say of it, the old one's deletion with ``delete_source``, and every way
the job ends without storing anything. The transcript's own rules: ``test_retime.py``."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from specivo_speech.blob.base import BlobStore
from specivo_speech.core import edits
from specivo_speech.stages.types import RecSegment, Word
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import deletions
from specivo_speech.store.tables import (
    audit_log,
    deletion_receipts,
    job_events,
    outbox_events,
    transcripts,
    usage_records,
)
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.webhooks import dispatch
from specivo_speech.workers import edit_job
from tests import audio_content, helpers, media_samples
from tests.conftest import Tenant, auth_headers, other_headers
from tests.test_edits import _edit, _get, _rows, _run, _tone, _worker
from tests.test_no_content_in_logs import _Records, captured  # noqa: F401 (a fixture)
from tests.v1 import error, field_codes, transcribe, upload
from tests.webhook_receiver import Receiver, running_receiver
from tests.webhooks_kit import config, local_settings, register

pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

SECRET = "Quillfeather"
SECRET_THAI = "สมปรารถนา"
FIELD = ("body", "retime_transcript_id", "invalid_value")


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


def _said(start: int, text: str, *words: tuple[str, int, int], language: str = "en", end: int = 0) -> RecSegment:
    return RecSegment(
        chunk_index=0,
        start_ms=start,
        end_ms=end or words[-1][2],
        text=text,
        text_raw=text.lower(),
        language=language,
        words=tuple(Word(w, s, e, 0.9) for w, s, e in words) or None,
        word_source="aligned" if words else None,
    )


# Three seconds: a name, the same name in Thai, and a segment without word times.
SAID = (
    _said(200, f"Call {SECRET} now.", ("Call", 200, 500), (SECRET, 600, 1000), ("now.", 1050, 1300)),
    _said(
        1400, f"ชื่อ{SECRET_THAI}ครับ", ("ชื่อ", 1400, 1600), (SECRET_THAI, 1600, 1900), ("ครับ", 1900, 2100), language="th"
    ),
    _said(2400, "Anna speaks.", end=2900),
)
HIDE = {"start_ms": 600, "end_ms": 1000}
HIDE_THAI = {"action": "beep", "start_ms": 1650, "end_ms": 1850}


async def _source(client: AsyncClient, test_settings, tmp_path, segments=SAID, **options: Any) -> tuple[str, str]:
    """(the uploaded file's id, its transcript's id)."""
    source = await _tone(client, tmp_path)
    resp = await transcribe(client, source["id"], **options)
    assert resp.status_code == 202, resp.text
    return source["id"], str(helpers.succeed(helpers.claim(), helpers.store_of(test_settings), segments))


async def _retime(client: AsyncClient, file_id: str, transcript_id: str, *ranges: dict, **options: Any):
    options = {"output": "archive", "retime_transcript_id": transcript_id, **options}
    return await _edit(client, file_id, *(ranges or (HIDE,)), **options)


async def _done(client: AsyncClient, store: BlobStore, resp) -> dict[str, Any]:
    assert resp.status_code == 202, resp.text
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] == "succeeded", done["error"]
    return done


def _blobs(store: BlobStore, tenant: Tenant) -> set[str]:
    return {b.key for b in store.list(f"t/{tenant.id}/")}


def _live_transcripts() -> set[str]:
    return {str(r["id"]) for r in _rows(transcripts) if r["deleted_at"] is None}


# -- the new transcript ------------------------------------------------------------------------


async def test_a_video_whose_audio_starts_later_is_edited_where_a_player_shows_it(
    client: AsyncClient, test_settings, tmp_path
) -> None:
    """The tone is at 3 to 5 s of a player; the audio starts at 2 s. Usage, lengths and the new
    transcript count the silence before the audio once, also when the output is edited again."""
    store = helpers.store_of(test_settings)
    video = media_samples.filmed(tmp_path / "late.mp4", 2.0, secs=5, flash_secs=3)
    source = await upload(client, video.read_bytes(), part_name="late.mp4")
    assert (await transcribe(client, source["id"])).status_code == 202
    said = (_said(3000, "Hidden.", end=4000), _said(4200, "Kept.", end=4900))
    old_id = str(helpers.succeed(helpers.claim(), store, said))
    file_id, start = source["id"], 4000
    for times in (1, 2):
        ranges = [{"transcript_id": old_id, "segment_ids": [0]}] if times == 1 else [{"start_ms": 0, "end_ms": 100}]
        options = {"retime_transcript_id": old_id} if times == 1 else {}
        done = await _done(client, store, await _edit(client, file_id, *ranges, output="archive", **options))
        (output,) = done["result"]["outputs"]
        assert abs(output["duration_ms"] - 5000) < 50
        used = [r["audio_ms"] for r in _rows(usage_records) if r["kind"] == "edit"]
        assert used == [output["duration_ms"]] * times
        (file_id,) = done["result"]["output_file_ids"]
        assert (await _get(client, f"/v1/files/{file_id}"))["media"]["duration_ms"] == output["duration_ms"]
        content = await client.get(f"/v1/files/{file_id}/content", headers=auth_headers())
        (tmp_path / "out.flac").write_bytes(content.content)
        assert abs(audio_content.onset_ms(audio_content.decode(tmp_path / "out.flac"), 0) - start) < 10
        if times == 1:
            new = await _get(client, f"/v1/transcripts/{done['result']['retimed_transcript_id']}")
            assert new["source"]["duration_ms"] == output["duration_ms"]
            assert [(s["text"], s["start_ms"]) for s in new["segments"]][-1] == ("Kept.", 4200)


async def test_the_edit_makes_the_transcript_of_its_output(client: AsyncClient, test_settings, tmp_path) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    before = await _get(client, f"/v1/transcripts/{old_id}")
    resp = await _retime(
        client, file_id, old_id, HIDE, {"action": "cut", "start_ms": 1650, "end_ms": 1850}, client_ref="redacted-1"
    )
    assert resp.json()["request"]["edit"]["retime_transcript_id"] == old_id
    done = await _done(client, store, resp)
    result = done["result"]
    new_id = result["retimed_transcript_id"]
    assert result["transcript_id"] is None and result["transcript_expires_at"] is not None
    (output_id,) = result["output_file_ids"]

    new = await _get(client, f"/v1/transcripts/{new_id}")
    assert new == await _get(client, f"/v1/jobs/{done['id']}/transcript")
    assert (new["id"], new["job_id"], new["client_ref"]) == (new_id, done["id"], "redacted-1")
    assert new["source"]["file_id"] == file_id
    assert new["source"]["duration_ms"] == result["outputs"][0]["duration_ms"]
    assert new["source"]["timeline"] == {"file_id": output_id, "edit_id": done["id"], "derived_from": old_id}
    assert [(s["text"], s["start_ms"], s["end_ms"], s["flags"]) for s in new["segments"]] == [
        ("Call now.", 200, 1300, ["edited"]),
        ("ชื่อครับ", 1400, 1900, ["edited"]),
        ("Anna speaks.", 2200, 2700, []),
    ]
    assert done["warnings"] == []
    # the old one is as it was
    assert await _get(client, f"/v1/transcripts/{old_id}") == before
    (used,) = [r for r in _rows(usage_records) if r["kind"] == "edit"]
    assert used["job_id"] == uuid.UUID(done["id"])
    # exports work on it as on any other
    vtt = await client.get(f"/v1/transcripts/{new_id}", params={"format": "vtt"}, headers=auth_headers())
    assert "Call now." in vtt.text and SECRET not in vtt.text


async def test_padding_counts_and_segments_can_name_the_ranges(client: AsyncClient, test_settings, tmp_path) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    resp = await _retime(client, file_id, old_id, HIDE, pad_ms=60)  # 540 to 1060: ``now.`` starts at 1050
    done = await _done(client, store, resp)
    new = await _get(client, f"/v1/transcripts/{done['result']['retimed_transcript_id']}")
    assert new["segments"][0]["text"] == "Call"
    by_segment = {"transcript_id": old_id, "segment_ids": [0, 1]}
    done = await _done(client, store, await _retime(client, file_id, old_id, by_segment))
    new = await _get(client, f"/v1/transcripts/{done['result']['retimed_transcript_id']}")
    assert [s["text"] for s in new["segments"]] == ["Anna speaks."]


async def test_a_text_that_is_kept_whole_is_named_on_the_job_and_in_the_document(
    client: AsyncClient, test_settings, tmp_path
) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    hide_all = {"start_ms": 100, "end_ms": 1350}
    done = await _done(
        client, store, await _retime(client, file_id, old_id, hide_all, {"start_ms": 2500, "end_ms": 2600})
    )
    (warning,) = done["warnings"]
    assert (warning["code"], warning["segments"], warning["segment_ids"]) == ("text_not_trimmed", 1, [1])
    assert "Anna" not in json.dumps(done, ensure_ascii=False)
    new = await _get(client, f"/v1/transcripts/{done['result']['retimed_transcript_id']}")
    assert new["segments"][1]["flags"] == ["edited_range_overlap"] and new["warnings"][0]["segment_ids"] == [1]


async def test_everything_removed_is_an_empty_transcript(client: AsyncClient, test_settings, tmp_path) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    done = await _done(client, store, await _retime(client, file_id, old_id, {"start_ms": 0, "end_ms": 3000}))
    new = await _get(client, f"/v1/transcripts/{done['result']['retimed_transcript_id']}")
    assert (new["segments"], new["languages"], new["stats"]["word_count"]) == ([], [], 0)


async def test_an_edit_of_an_edit(client: AsyncClient, test_settings, tmp_path) -> None:
    """The second edit takes the first's transcript, which is on the first's output; the
    submit's idea of a transcript's timeline is the document's own, for both."""
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.store.repos import jobs as jobs_repo
    from specivo_speech.store.repos import transcripts as repo

    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    cut = {"action": "cut", "start_ms": 550, "end_ms": 1050}
    first = (await _done(client, store, await _retime(client, file_id, old_id, cut)))["result"]
    (output_id,), first_id = first["output_file_ids"], first["retimed_transcript_id"]
    # each transcript only with its own file
    assert field_codes(await _retime(client, output_id, old_id)) == [FIELD]
    assert field_codes(await _retime(client, file_id, first_id)) == [FIELD]
    second = (
        await _done(client, store, await _retime(client, output_id, first_id, {"start_ms": 1100, "end_ms": 1400}))
    )["result"]
    new = await _get(client, f"/v1/transcripts/{second['retimed_transcript_id']}")
    assert [s["text"] for s in new["segments"]] == ["Call now.", "ชื่อครับ", "Anna speaks."]
    assert new["source"]["file_id"] == file_id and new["source"]["timeline"]["derived_from"] == first_id
    tenant = TenantContext(_rows(transcripts)[0]["tenant_id"])
    for transcript_id in (old_id, first_id, second["retimed_transcript_id"]):
        document = await _get(client, f"/v1/transcripts/{transcript_id}")
        with begin(tenant) as conn:
            row = repo.get(conn, tenant, uuid.UUID(transcript_id))
            assert row is not None
            (named,) = jobs_repo.timeline_files(conn, tenant, row.id, row.job_id)
            assert str(named) == document["source"]["timeline"]["file_id"]


async def test_what_was_removed_is_nowhere(
    client: AsyncClient,
    north: Tenant,
    receiver: Receiver,
    test_settings,
    tmp_path,
    captured: _Records,  # noqa: F811
) -> None:
    """The whole document, the job, its events, the outbox, the webhook, the audit log, the
    receipts and every log line: without the removed words."""
    await register(client, receiver.url)
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path, metadata={"who": SECRET})
    while dispatch.fan_out():  # the transcription's own event, with its metadata
        pass
    dispatch.deliver_due(config())
    receiver.received.clear()
    captured.records.clear()
    done = await _done(client, store, await _retime(client, file_id, old_id, HIDE, HIDE_THAI, delete_source=True))
    while dispatch.fan_out():
        pass
    assert all(o.ok for o in dispatch.deliver_due(config()))
    bodies = [r.body.decode() for r in receiver.received]
    assert any('"job.succeeded"' in b and done["result"]["retimed_transcript_id"] in b for b in bodies)
    new = await _get(client, f"/v1/transcripts/{done['result']['retimed_transcript_id']}")
    job_id = uuid.UUID(done["id"])
    stored = {
        "document": new,
        "job": done,
        "job row": [r for r in _rows(jobs_table) if r["id"] == job_id],
        "events": [r for r in _rows(job_events) if r["job_id"] == job_id],
        "outbox": [r for r in _rows(outbox_events) if r["subject_id"] != uuid.UUID(old_id)],
        "audit": _rows(audit_log),
        "receipts": _rows(deletion_receipts),
        "webhooks": bodies,
        "logs": list(captured.texts()),
        "transcript rows": _rows(transcripts),
    }
    for name, value in stored.items():
        text = json.dumps(value, ensure_ascii=False, default=str).casefold()
        for said in (SECRET, SECRET_THAI):
            assert said.casefold() not in text and json.dumps(said)[1:-1].casefold() not in text, name
        if name != "document":  # nor anything else that was said
            assert "anna speaks" not in text, name


def _sized(transcript_id: str, json_bytes: int) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(transcripts).where(transcripts.c.id == uuid.UUID(transcript_id)).values(json_bytes=json_bytes)
        )


# -- refused at submit ---------------------------------------------------------------------------------


async def test_a_transcript_that_cannot_be_retimed_is_refused_at_submit(
    client: AsyncClient, test_settings, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id, old_id = await _source(client, test_settings, tmp_path)
    other_file, other_id = await _source(client, test_settings, tmp_path)
    assert field_codes(await _retime(client, file_id, str(uuid.uuid4()))) == [FIELD]
    assert field_codes(await _retime(client, file_id, other_id)) == [FIELD]
    assert field_codes(await _retime(client, file_id, "not-an-id"))
    assert field_codes(await _retime(client, file_id, old_id, stream=1)) == [FIELD]  # not what was transcribed
    # another tenant's: as unknown
    audio = await client.get(f"/v1/files/{file_id}/content", headers=auth_headers())
    theirs = await upload(client, audio.content, headers=other_headers(), part_name="t.wav")
    assert field_codes(await _retime(client, theirs["id"], old_id, headers=other_headers())) == [FIELD]
    # an unknown file is 404 first
    assert (await _retime(client, str(uuid.uuid4()), old_id)).status_code == 404
    for render_mb, too_large in ((64, edits.MAX_RETIME_BYTES + 1), (2, 2 * 1024 * 1024 + 1)):  # the smaller counts
        monkeypatch.setattr(test_settings, "transcript_render_max_mb", render_mb)
        _sized(other_id, too_large)
        refused = error(await _retime(client, other_file, other_id), 413)
        assert (refused["code"], refused["details"]) == ("too_large", {"max_bytes": too_large - 1})
        _sized(other_id, too_large - 1)
        assert (await _retime(client, other_file, other_id)).status_code == 202
    gone = await client.delete(f"/v1/transcripts/{old_id}", headers=auth_headers())
    assert gone.status_code < 300
    assert field_codes(await _retime(client, file_id, old_id)) == [FIELD]


async def test_the_option_is_part_of_what_the_request_means(client: AsyncClient, test_settings, tmp_path) -> None:
    file_id, old_id = await _source(client, test_settings, tmp_path)
    headers = auth_headers() | {"Idempotency-Key": "edit-1"}
    first = await _retime(client, file_id, old_id, headers=headers)
    again = await _retime(client, file_id, old_id, headers=headers)
    assert first.json()["id"] == again.json()["id"]
    without = await _edit(client, file_id, HIDE, output="archive", headers=headers)
    assert error(without, 409)["code"] == "idempotency_key_reused"


async def test_without_the_option_nothing_is_new(client: AsyncClient, test_settings, tmp_path) -> None:
    file_id, old_id = await _source(client, test_settings, tmp_path)
    resp = await _edit(client, file_id, HIDE, output="archive")
    assert resp.json()["request"]["edit"]["retime_transcript_id"] is None
    done = await _done(client, helpers.store_of(test_settings), resp)
    assert (done["result"]["retimed_transcript_id"], done["result"]["transcript_expires_at"]) == (None, None)
    assert _live_transcripts() == {old_id}
    none = await client.get(f"/v1/jobs/{done['id']}/transcript", headers=auth_headers())
    assert error(none, 409)["code"] == "transcript_unavailable"


# -- delete_source, retention and the job's deletion ---------------------------------------------------


async def test_delete_source_takes_the_old_transcript_along(
    client: AsyncClient, north: Tenant, test_settings, tmp_path
) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    resp = await _retime(client, file_id, old_id, delete_source=True)
    done = await _done(client, store, resp)
    result = done["result"]
    receipt = result["deletion_receipt"]
    assert result["source_deleted"] is True
    assert (receipt["file_ids"], receipt["transcript_ids"], receipt["blobs"]) == ([file_id], [old_id], 2)
    stored = await _get(client, f"/v1/deletion-receipts/{receipt['id']}")
    assert (stored["transcript_ids"], stored["blobs_removed"], stored["cause"]) == ([old_id], 2, "delete_source")
    gone = await client.get(f"/v1/transcripts/{old_id}", headers=auth_headers())
    assert error(gone, 410)["code"] == "transcript_deleted"
    assert len(_blobs(store, north)) == 2  # the output and the new transcript
    (event,) = [r for r in _rows(outbox_events) if r["type"] == "transcript.deleted"]
    told = event["payload"]["transcript"]
    assert (told["id"], told["cause"], told["receipt_id"]) == (old_id, "delete_source", receipt["id"])
    assert _live_transcripts() == {result["retimed_transcript_id"]}


async def test_a_source_in_use_keeps_the_old_transcript_too(
    client: AsyncClient, north: Tenant, test_settings, tmp_path
) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    resp = await _retime(client, file_id, old_id, delete_source=True)
    other = await client.post("/v1/conversions", json={"file_id": file_id, "preset": "archive"}, headers=auth_headers())
    assert other.status_code == 202
    done = await _done(client, store, resp)
    assert (done["result"]["source_deleted"], done["result"]["deletion_receipt"]) == (False, None)
    assert [w["code"] for w in done["warnings"]] == ["source_in_use"]
    assert _live_transcripts() == {old_id, done["result"]["retimed_transcript_id"]}
    assert [r for r in _rows(outbox_events) if r["type"] == "transcript.deleted"] == []
    assert (await _get(client, f"/v1/files/{file_id}"))["status"] == "ready"


async def test_the_jobs_deletion_takes_its_transcript(
    client: AsyncClient, north: Tenant, test_settings, tmp_path
) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    before = _blobs(store, north)
    done = await _done(client, store, await _retime(client, file_id, old_id))
    new_id = done["result"]["retimed_transcript_id"]
    (row,) = [r for r in _rows(transcripts) if str(r["id"]) == new_id]
    assert row["expires_at"] is not None  # the job's own period
    assert (await client.delete(f"/v1/jobs/{done['id']}", headers=auth_headers())).status_code < 300
    assert _blobs(store, north) == before and _live_transcripts() == {old_id}
    (event,) = [r for r in _rows(outbox_events) if r["type"] == "transcript.deleted"]
    assert event["payload"]["transcript"]["id"] == new_id


# -- what ends the job with nothing stored ---------------------------------------------------------------


def _nothing_stored(store: BlobStore, tenant: Tenant, before: set[str], live: set[str]) -> None:
    assert _blobs(store, tenant) == before
    assert _live_transcripts() == live
    assert [r for r in _rows(usage_records) if r["kind"] == "edit"] == []
    assert [r for r in _rows(deletion_receipts) if r["cause"] == "delete_source"] == []


@pytest.mark.parametrize("when", ["queued", "edited"])
async def test_a_transcript_deleted_before_the_end_fails_the_job(
    client: AsyncClient, north: Tenant, test_settings, tmp_path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    resp = await _retime(client, file_id, old_id, delete_source=True)

    def delete() -> None:
        with begin(north.context) as conn:  # the row only: the worker must not go by the blob
            deletions.delete_transcripts(conn, north.context, [uuid.UUID(old_id)], deletions.Asked("api"))

    if when == "queued":
        delete()
    else:
        real = edit_job.edit_transcript.carry

        def carried(*args: Any) -> Any:
            found = real(*args)
            delete()
            return found

        monkeypatch.setattr(edit_job.edit_transcript, "carry", carried)
    before = _blobs(store, north)
    done = await _run(client, store, resp.json()["id"])
    assert (done["status"], done["error"]["code"]) == ("failed", "transcript_missing")
    assert done["error"]["retryable"] is False and done["result"] is None
    _nothing_stored(store, north, before, set())
    assert (await _get(client, f"/v1/files/{file_id}"))["status"] == "ready"


@pytest.mark.parametrize("broken", ["bytes", "timeline", "size", "missing"])
async def test_a_document_the_worker_cannot_use_fails_the_job(
    client: AsyncClient,
    north: Tenant,
    test_settings,
    tmp_path,
    broken: str,
    captured: _Records,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    resp = await _retime(client, file_id, old_id)
    (row,) = _rows(transcripts)
    if broken == "bytes":
        store.for_tenant(north.context).put_bytes(row["blob_key"], b"not a transcript")
    elif broken == "timeline":
        from specivo_speech.transcript import storage

        document = await _get(client, f"/v1/transcripts/{old_id}")
        document["source"]["timeline"]["file_id"] = str(uuid.uuid4())
        store.for_tenant(north.context).put_bytes(row["blob_key"], storage.encode(document).content)
    elif broken == "missing":
        store.for_tenant(north.context).remove([row["blob_key"]])
    worker = _worker(store)
    if broken == "size":
        monkeypatch.setattr(edits, "MAX_RETIME_BYTES", 100)
    before = _blobs(store, north)
    assert worker.round(threading.Event())
    done = await _get(client, f"/v1/jobs/{resp.json()['id']}")
    code = "transcript_missing" if broken == "missing" else "retime_failed"
    assert (done["status"], done["error"]["code"]) == ("failed", code)
    _nothing_stored(store, north, before, {old_id})
    assert not any(SECRET in text for text in captured.texts())


async def test_a_lost_claim_leaves_neither_file_nor_transcript(
    client: AsyncClient, north: Tenant, test_settings, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    before = _blobs(store, north)
    monkeypatch.setattr(edit_job.jobs, "succeed", lambda *a, **kw: False)
    resp = await _retime(client, file_id, old_id, delete_source=True)
    done = await _run(client, store, resp.json()["id"])
    assert done["status"] != "succeeded"
    _nothing_stored(store, north, before, {old_id})
    assert (await _get(client, f"/v1/files/{file_id}"))["status"] == "ready"


async def test_a_second_attempt_stores_one_transcript(
    client: AsyncClient, north: Tenant, test_settings, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store fails while the new transcript is written: the output goes again, and the next
    attempt makes both."""
    store = helpers.store_of(test_settings)
    file_id, old_id = await _source(client, test_settings, tmp_path)
    before = _blobs(store, north)
    real, calls = edit_job.write_transcript, []

    def fails_once(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("no room")
        return real(*args)

    monkeypatch.setattr(edit_job, "write_transcript", fails_once)
    resp = await _retime(client, file_id, old_id)
    waiting = await _run(client, store, resp.json()["id"])
    assert waiting["status"] == "queued"
    _nothing_stored(store, north, before, {old_id})
    helpers.set_run_after(uuid.UUID(waiting["id"]), 1)
    done = await _run(client, store, waiting["id"])
    assert done["status"] == "succeeded", done["error"]
    assert _live_transcripts() == {old_id, done["result"]["retimed_transcript_id"]}
    assert len(_blobs(store, north)) == len(before) + 2


def test_the_option_is_stored_only_when_it_is_given() -> None:
    """A request stored or fingerprinted before 0.4.0 stays what it was."""
    from specivo_speech.core import edits

    given = {"operations": [HIDE]}
    assert "retime_transcript_id" not in edits.parse(given).to_json()
    asked = edits.parse({**given, "retime_transcript_id": str(uuid.uuid4())})
    assert edits.parse(asked.to_json()) == asked
    with pytest.raises(edits.InvalidEdit):
        edits.parse({**given, "retime_transcript_id": "x"})
