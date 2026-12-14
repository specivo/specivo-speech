"""Edits with ``channels: split`` end to end: one output per channel of a two-channel call, the
same ranges in each, one time map, one re-timed transcript that every output can use."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from specivo_speech.blob.base import BlobStore
from specivo_speech.store.tables import outbox_events, transcripts, usage_records
from tests import audio_content, helpers
from tests.audio_content import LEFT_HZ, RIGHT_HZ, SECRET_HZ, decode, level
from tests.conftest import Tenant, auth_headers
from tests.test_edit_retime import FIELD, SAID, SECRET, _blobs, _done, _live_transcripts, _retime
from tests.test_edits import _edit, _file_keys, _get, _receipts, _rows, _run
from tests.v1 import field_codes, transcribe, upload
from tests.webhooks_kit import local_settings

pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

HIDE = {"start_ms": 600, "end_ms": 1000}
CUT = {"action": "cut", "start_ms": 2000, "end_ms": 2500}
SPLIT = {"preset": "archive", "channels": "split"}


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


async def _call(client: AsyncClient, tmp_path: Path) -> dict[str, Any]:
    """Two channels; the word to hide is in the second, and between the ranges is another one."""
    audio = audio_content.recording(secrets=((1, 600, 1000), (0, 2000, 2500)))
    made = audio_content.write(tmp_path / "call.wav", audio)
    return await upload(client, made.read_bytes(), part_name="call.wav")


async def _said(client: AsyncClient, test_settings, file_id: str) -> str:
    resp = await transcribe(client, file_id)
    assert resp.status_code == 202, resp.text
    return str(helpers.succeed(helpers.claim(), helpers.store_of(test_settings), SAID))


async def _audio(client: AsyncClient, file_id: str, directory: Path):
    resp = await client.get(f"/v1/files/{file_id}/content", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    path = directory / file_id
    path.write_bytes(resp.content)
    return decode(path)


@pytest.mark.parametrize("output", [SPLIT, {"format": {"codec": "mp3"}, "channels": "split"}], ids=["preset", "custom"])
async def test_each_channel_is_an_output_and_the_secret_is_in_none(
    client: AsyncClient, test_settings, tmp_path: Path, output: dict[str, Any]
) -> None:
    store = helpers.store_of(test_settings)
    source = await _call(client, tmp_path)
    done = await _done(client, store, await _edit(client, source["id"], HIDE, CUT, output=output, delete_source=True))
    result = done["result"]
    assert [o["file_id"] for o in result["outputs"]] == result["output_file_ids"]
    assert [(o["channel"], o["channels"]) for o in result["outputs"]] == [(0, 1), (1, 1)]
    assert [(a["action"], a["start_ms"]) for a in result["applied"]] == [("silence", 600), ("cut", 2000)]
    for file_id, own, other in zip(result["output_file_ids"], (LEFT_HZ, RIGHT_HZ), (RIGHT_HZ, LEFT_HZ), strict=True):
        audio = await _audio(client, file_id, tmp_path)
        assert abs(len(audio) / 48 - 5500) <= 50
        one = audio[:, 0]
        assert level(one, own, 1200, 1900) > -15 and level(one, other, 1200, 1900) < -60
        assert all(level(one, SECRET_HZ, start, start + 100) < -40 for start in range(0, 3800, 50))
    # one time map for all, which names none of them
    assert (result["time_map"]["output_file_id"], result["time_map"]["output_duration_ms"]) == (None, 5500)
    assert await _get(client, f"/v1/edits/{done['id']}/time-map") == result["time_map"] | {"job_ids": None}
    # deleted: the input, not what was made of it
    assert result["source_deleted"] and result["deletion_receipt"]["file_ids"] == [source["id"]]
    listed = await client.get("/v1/files", params={"role": "edited"}, headers=auth_headers())
    assert {f["id"] for f in listed.json()["data"]} == set(result["output_file_ids"])
    assert all(f["derived_from"] == source["id"] for f in listed.json()["data"])
    # counted as a split conversion is: the audio of every output
    (used,) = [r for r in _rows(usage_records) if r["kind"] == "edit"]
    assert used["audio_ms"] == sum(o["duration_ms"] for o in result["outputs"]) == 11_000
    (event,) = [r for r in _rows(outbox_events) if r["type"] == "job.succeeded"]
    assert event["payload"]["output_file_ids"] == result["output_file_ids"]
    # and all deleted with their job
    assert (await client.delete(f"/v1/jobs/{done['id']}", headers=auth_headers())).status_code == 204
    for file_id in result["output_file_ids"]:
        assert (await _get(client, f"/v1/files/{file_id}"))["status"] == "deleted"


async def test_a_chain_goes_on_from_every_output(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await _call(client, tmp_path)
    first = await _done(client, store, await _edit(client, source["id"], CUT, output=SPLIT))
    for middle in first["result"]["output_file_ids"]:
        second = await _done(client, store, await _edit(client, middle, {"start_ms": 100, "end_ms": 300}))
        composed = await _get(client, f"/v1/edits/{second['id']}/time-map?relative_to={source['id']}")
        assert composed["job_ids"] == [first["id"], second["id"]]
        assert composed["output_file_id"] == second["result"]["output_file_ids"][0]
        assert [s["kind"] for s in composed["spans"]] == ["keep", "silence", "keep", "cut", "keep"]
    # a split at the end of a chain: the composed map names none of the outputs either
    last = await _done(client, store, await _edit(client, middle, CUT, output={"channels": "split"}))
    composed = await _get(client, f"/v1/edits/{last['id']}/time-map?relative_to={source['id']}")
    assert composed["job_ids"] == [first["id"], last["id"]]
    assert composed["output_file_id"] == last["result"]["time_map"]["output_file_id"]


async def test_one_new_transcript_is_on_every_outputs_timeline(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    source = await _call(client, tmp_path)
    old_id = await _said(client, test_settings, source["id"])
    cut = {"action": "cut", "start_ms": 600, "end_ms": 1000}
    first = (await _done(client, store, await _retime(client, source["id"], old_id, cut, output=SPLIT)))["result"]
    left, right = first["output_file_ids"]
    new_id = first["retimed_transcript_id"]
    new = await _get(client, f"/v1/transcripts/{new_id}")
    assert new["source"]["timeline"]["file_id"] == left  # it names the first
    assert [(s["text"], s["start_ms"]) for s in new["segments"]][0] == ("Call now.", 200)
    assert SECRET not in str(new)
    assert len(_live_transcripts()) == 2
    # ... and the second is as good: by segment, and carried on through another edit
    again = {"start_ms": 1100, "end_ms": 1400}
    for output in (left, right):
        resp = await _edit(client, output, {"transcript_id": new_id, "segment_ids": [2]}, output="archive")
        assert resp.status_code == 202, resp.text
        assert resp.json()["request"]["edit"]["operations"] == [{"action": "silence", "start_ms": 2000, "end_ms": 2500}]
        assert (await _run(client, store, resp.json()["id"]))["status"] == "succeeded"
        done = await _done(client, store, await _retime(client, output, new_id, again))
        next_one = await _get(client, f"/v1/transcripts/{done['result']['retimed_transcript_id']}")
        assert next_one["source"]["timeline"] == {
            "file_id": done["result"]["output_file_ids"][0],
            "edit_id": done["id"],
            "derived_from": new_id,
        }
        # the next one is on its own output only
        mine = done["result"]["retimed_transcript_id"]
        assert field_codes(await _retime(client, left, mine)) == [FIELD]
        assert field_codes(await _edit(client, right, {"transcript_id": mine, "segment_ids": [0]})) == [
            ("body", "operations[0].transcript_id", "invalid_value")
        ]
    # neither the old transcript nor the new one fits the other side of the edit
    assert field_codes(await _retime(client, right, old_id)) == [FIELD]
    assert field_codes(await _retime(client, source["id"], new_id)) == [FIELD]


async def test_a_failed_channel_stores_nothing(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second channel was not edited: no file, no transcript, no usage, nothing deleted."""
    from specivo_speech.media import edit_audio

    store = helpers.store_of(test_settings)
    source = await _call(client, tmp_path)
    old_id = await _said(client, test_settings, source["id"])
    before = _blobs(store, north)
    real, calls = edit_audio.render, []

    def only_the_first(*args):
        calls.append(1)
        if len(calls) == 1:
            real(*args)

    monkeypatch.setattr(edit_audio, "render", only_the_first)
    resp = await _retime(client, source["id"], old_id, HIDE, output=SPLIT, delete_source=True)
    failed = await _run(client, store, resp.json()["id"])
    assert (failed["status"], failed["error"]["code"], failed["result"]) == ("failed", "media_check_failed", None)
    assert len(calls) == 2
    _nothing_is_new(store, north, before, old_id)
    assert (await _get(client, f"/v1/files/{source['id']}"))["status"] == "ready"


async def test_an_output_that_cannot_be_stored_takes_the_stored_ones_along(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.workers import edit_job

    store = helpers.store_of(test_settings)
    source = await _call(client, tmp_path)
    old_id = await _said(client, test_settings, source["id"])
    before = _blobs(store, north)
    real, stored = edit_job.store_output, []

    def second_fails(blobs, path, file_id):
        if stored:
            raise OSError("no space left")
        stored.append(real(blobs, path, file_id))
        return stored[-1]

    monkeypatch.setattr(edit_job, "store_output", second_fails)
    done = await _run(client, store, (await _edit(client, source["id"], HIDE, output=SPLIT)).json()["id"])
    assert done["status"] != "succeeded" and len(stored) == 1
    _nothing_is_new(store, north, before, old_id)
    monkeypatch.undo()
    monkeypatch.setattr(edit_job.jobs, "succeed", lambda *a, **kw: False)  # the claim is lost at the end
    source = await _call(client, tmp_path)
    before = _blobs(store, north)
    done = await _run(client, store, (await _edit(client, source["id"], HIDE, output=SPLIT)).json()["id"])
    assert done["status"] != "succeeded"
    _nothing_is_new(store, north, before, old_id)


def _nothing_is_new(store: BlobStore, tenant: Tenant, before: set[str], transcript_id: str) -> None:
    assert _blobs(store, tenant) == before and _file_keys(store, tenant)
    assert _live_transcripts() == {transcript_id} and len(_rows(transcripts)) == 1
    assert _receipts() == [] and [r for r in _rows(usage_records) if r["kind"] == "edit"] == []


async def test_more_channels_than_a_split_takes_fails_the_job(
    client: AsyncClient, test_settings, tmp_path: Path
) -> None:
    made = audio_content.write(tmp_path / "nine.wav", audio_content.recording(channels=tuple(range(300, 1200, 100))))
    source = await upload(client, made.read_bytes(), part_name="nine.wav")
    resp = await _edit(client, source["id"], HIDE, output=SPLIT)
    failed = await _run(client, helpers.store_of(test_settings), resp.json()["id"])
    assert (failed["status"], failed["error"]["code"]) == ("failed", "too_many_channels")


async def test_the_job_shows_what_was_asked(client: AsyncClient, tmp_path: Path) -> None:
    source = await _call(client, tmp_path)
    resp = await _edit(client, source["id"], HIDE, output={"format": {"codec": "aac"}, "channels": "split"})
    assert resp.status_code == 202, resp.text
    assert resp.json()["request"]["edit"]["output"] == {
        "preset": "custom",
        "format": {"codec": "aac", "container": "m4a", "sample_rate": 44100, "bitrate_kbps": None},
        "container": None,
        "channels": "split",
    }
    assert uuid.UUID(resp.json()["id"])
