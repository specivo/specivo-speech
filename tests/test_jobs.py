"""``POST /v1/transcriptions`` and ``/v1/jobs``: create, read, list, cancel, retry, delete,
history and transcripts."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update

from specivo_speech.core.ids import id_time
from specivo_speech.stages.types import RecSegment
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.tables import files, job_events, jobs, outbox_events, transcripts
from specivo_speech.store.tables import workers as workers_table
from specivo_speech.transcript.v1 import Transcript
from tests import helpers
from tests.conftest import auth_headers, other_headers
from tests.transcript_checks import assert_valid
from tests.v1 import CONTENT, create_job, error, field_codes, transcribe, upload

# Also run on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = pytest.mark.both_dialects


def _rows(table, **where):
    stmt = select(table)
    for name, value in where.items():
        stmt = stmt.where(table.c[name] == value)
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(stmt).mappings()]


def _blob_files(settings) -> list[Path]:
    return [p for p in Path(settings.blob_local_dir).rglob("*") if p.is_file()]


async def _get(client: AsyncClient, job_id: str, headers=None) -> dict:
    resp = await client.get(f"/v1/jobs/{job_id}", headers=headers or auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


def _succeed(test_settings) -> uuid.UUID:
    return helpers.succeed(helpers.claim(), helpers.store_of(test_settings))


class TestCreateFromAFile:
    async def test_queues_a_job_and_answers_202_with_location(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], client_ref="lesson-1", metadata={"course": "a1"})
        assert resp.status_code == 202, resp.text
        job = resp.json()
        assert resp.headers["location"] == f"/v1/jobs/{job['id']}"
        assert (job["type"], job["status"], job["input_file_id"]) == ("transcription", "queued", file["id"])
        assert (job["client_ref"], job["metadata"]) == ("lesson-1", {"course": "a1"})
        assert (job["result"], job["error"], job["warnings"], job["cancel_requested"]) == (None, None, [], False)
        assert await _get(client, job["id"]) == job

    async def test_every_default_is_resolved_into_the_request(self, client: AsyncClient) -> None:
        job = await create_job(client)
        assert job["request"] == {
            "transcription": {
                "language": "auto",
                "tier": "balanced",
                "language_candidates": None,
                "code_switching": None,
                "models": {
                    "recognition": "whisper-large-v3",
                    "alignment": None,
                    "diarization": None,
                    # detected: each language that has a recogniser of its own goes to it
                    "recognition_by_language": {"ru": "gigaam-v4-ctc", "th": "whisper-th-large-v3-combined"},
                },
                "word_timings": "preferred",
                "diarization": {"mode": "preferred"},
                "retention": {"source": "keep"},
                "processing": "any",
            },
            "conversion": None,  # the member of another job type (added in 0.2.0)
            "edit": None,
            # The periods fixed at submit (added in 0.2.0): the deployment's defaults.
            "expiry": {"job_days": 90, "output_days": 7, "transcript_days": 30},
        }

    async def test_the_tenants_default_language_applies(self, client: AsyncClient) -> None:
        job = await create_job(client, headers=other_headers())
        assert job["request"]["transcription"]["language"] == "th"

    async def test_options_are_kept(self, client: AsyncClient) -> None:
        job = await create_job(
            client,
            language="en",
            models={"recognition": "whisper-small"},
            diarization="off",
            retention={"source": "delete_on_success"},
            priority=3,
        )
        settings = job["request"]["transcription"]
        assert (settings["language"], settings["models"]["recognition"]) == ("en", "whisper-small")
        assert (settings["diarization"], settings["retention"]) == ({"mode": "off"}, {"source": "delete_on_success"})
        assert job["priority"] == 3

    async def test_records_a_created_event(self, client: AsyncClient) -> None:
        job = await create_job(client)
        events = (await client.get(f"/v1/jobs/{job['id']}/events", headers=auth_headers())).json()
        assert [e["kind"] for e in events["data"]] == ["created"]


class TestCreateRefused:
    async def test_unknown_fields_name_their_path(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], retention={"source": "keep", "audio_days": 3}, speed=2)
        assert sorted(field_codes(resp)) == [
            ("body", "retention.audio_days", "unknown_field"),
            ("body", "speed", "unknown_field"),
        ]

    async def test_invalid_values(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], priority=12, word_timings="always")
        assert sorted(field_codes(resp)) == [
            ("body", "priority", "out_of_range"),
            ("body", "word_timings", "invalid_value"),
        ]

    async def test_missing_file_id(self, client: AsyncClient) -> None:
        resp = await client.post("/v1/transcriptions", json={}, headers=auth_headers())
        assert field_codes(resp) == [("body", "file_id", "missing")]

    async def test_malformed_json_is_400(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/v1/transcriptions",
            content=b"{not json",
            headers={**auth_headers(), "Content-Type": "application/json"},
        )
        assert error(resp, 400)["code"] == "bad_request"

    async def test_unsupported_media_type(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/v1/transcriptions", content=b"x", headers={**auth_headers(), "Content-Type": "text/plain"}
        )
        assert error(resp, 415)["code"] == "unsupported_media_type"

    @pytest.mark.parametrize(
        ("options", "code"),
        [
            ({"models": {"recognition": "whisper-tiny-unknown"}}, "model_unavailable"),
            ({"models": {"recognition": "gigaam-v4-ctc"}, "language": "th"}, "unsupported_language"),
        ],
    )
    async def test_what_cannot_run_is_422(self, client: AsyncClient, options: dict, code: str) -> None:
        file = await upload(client)
        assert error(await transcribe(client, file["id"], **options), 422)["code"] == code
        assert _rows(jobs) == []

    async def test_required_diarization_with_no_diarizer_installed_is_422(self, client: AsyncClient) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(delete(workers_table))
        helpers.register_inference_worker([m for m in helpers.TEST_MODELS if m != "pyannote-community-1"])
        file = await upload(client)
        found = error(await transcribe(client, file["id"], language="en", diarization="required"), 422)
        assert found["code"] == "diarization_unavailable" and _rows(jobs) == []

    async def test_a_model_that_is_not_installed(self, client: AsyncClient) -> None:
        file = await upload(client)
        found = error(await transcribe(client, file["id"], models={"recognition": "whisper-medium"}), 422)
        assert (found["code"], found["details"]["model"]) == ("model_unavailable", "whisper-medium")
        assert "whisper-small" in found["details"]["available"]

    async def test_a_language_nobody_covers_is_422(self, client: AsyncClient) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(delete(workers_table))
        helpers.register_inference_worker(["gigaam-v4-ctc", "silero-vad-v6"])
        file = await upload(client)
        found = error(await transcribe(client, file["id"], language="th"), 422)
        assert (found["code"], found["details"]["supported"]) == ("unsupported_language", ["ru"])

    async def test_no_inference_worker_is_503(self, client: AsyncClient) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(delete(workers_table))
        file = await upload(client)
        resp = await transcribe(client, file["id"])
        found = error(resp, 503)
        assert (found["code"], found["retryable"]) == ("not_ready", True) and _rows(jobs) == []

    async def test_the_plan_is_stored_and_shown(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], language="th", tier="accurate")
        assert resp.status_code == 202, resp.text
        plan = resp.json()["plan"]
        stages = plan["stages"]
        assert stages["recognition"] == {"status": "planned", "model": "whisper-th-large-v3-combined", "rule": "tier"}
        assert stages["alignment"]["models"] == {"th": "wav2vec2-large-xlsr-53-th"}
        assert stages["diarization"]["model"] == "pyannote-community-1"
        assert resp.json()["request"]["transcription"]["tier"] == "accurate"

    async def test_a_deleted_file(self, client: AsyncClient) -> None:
        file = await upload(client)
        await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())
        assert error(await transcribe(client, file["id"]), 409)["code"] == "file_deleted"

    async def test_a_pending_file_is_retryable(self, client: AsyncClient) -> None:
        file = await upload(client)
        with guard.unguarded(), begin() as conn:
            conn.execute(update(files).where(files.c.id == uuid.UUID(file["id"])).values(status="pending"))
        resp = await transcribe(client, file["id"])
        found = error(resp, 409)
        assert (found["code"], found["retryable"]) == ("file_not_ready", True)
        assert int(resp.headers["retry-after"]) > 0


class TestPriority:
    async def test_up_to_the_default_maximum(self, client: AsyncClient) -> None:
        assert (await create_job(client, priority=5))["priority"] == 5

    async def test_above_the_tenants_maximum(self, client: AsyncClient) -> None:
        file = await upload(client)
        found = error(await transcribe(client, file["id"], priority=6), 422)
        assert (found["code"], found["details"]) == ("priority_not_allowed", {"max_priority": 5})
        assert _rows(jobs) == []

    async def test_the_operator_raises_the_maximum(self, client: AsyncClient, north) -> None:
        from specivo_speech.core import quotas
        from specivo_speech.store.repos import tenants

        with begin() as conn:
            tenants.set_quota(conn, north.id, quotas.MAX_PRIORITY, 8)
        assert (await create_job(client, priority=8))["priority"] == 8
        file = await upload(client)
        assert error(await transcribe(client, file["id"], priority=9), 422)["code"] == "priority_not_allowed"

    async def test_multipart_is_checked_before_the_upload_is_stored(self, client: AsyncClient, test_settings) -> None:
        resp = await client.post(
            "/v1/transcriptions",
            data={"options": json.dumps({"priority": 9})},
            files={"file": ("t.mp3", CONTENT, "audio/mpeg")},
            headers=auth_headers(),
        )
        assert error(resp, 422)["code"] == "priority_not_allowed"
        assert _rows(files) == [] and _blob_files(test_settings) == []


class TestCreateMultipart:
    async def _post(self, client: AsyncClient, options: dict | str | None = None, content: bytes = CONTENT):
        data = {"filename": "lesson.mp3"}
        if options is not None:
            data["options"] = options if isinstance(options, str) else json.dumps(options)
        return await client.post(
            "/v1/transcriptions",
            data=data,
            files={"file": ("lesson.mp3", content, "audio/mpeg")},
            headers=auth_headers(),
        )

    async def test_uploads_and_queues_in_one_call(self, client: AsyncClient, test_settings) -> None:
        resp = await self._post(client, {"language": "en", "client_ref": "one-call"})
        assert resp.status_code == 202, resp.text
        job = resp.json()
        assert resp.headers["location"] == f"/v1/jobs/{job['id']}"
        assert (job["client_ref"], job["request"]["transcription"]["language"]) == ("one-call", "en")
        file = (await client.get(f"/v1/files/{job['input_file_id']}", headers=auth_headers())).json()
        assert (file["filename"], file["bytes"], file["status"]) == ("lesson.mp3", len(CONTENT), "ready")

    async def test_option_errors_name_the_form_field_path(self, client: AsyncClient, test_settings) -> None:
        resp = await self._post(client, {"diarization": {"mode": "sometimes"}, "colour": "red"})
        assert sorted(field_codes(resp)) == [
            ("form", "options.colour", "unknown_field"),
            ("form", "options.diarization.mode", "invalid_value"),
        ]
        assert _rows(files) == [] and _blob_files(test_settings) == []

    async def test_options_that_are_not_json(self, client: AsyncClient) -> None:
        assert field_codes(await self._post(client, "{nope")) == [("form", "options", "invalid_json")]

    async def test_what_cannot_run_stores_nothing(self, client: AsyncClient, test_settings) -> None:
        resp = await self._post(client, {"models": {"recognition": "gigaam-v4-ctc"}, "language": "th"})
        assert error(resp, 422)["code"] == "unsupported_language"
        assert _rows(files) == [] and _blob_files(test_settings) == []

    async def test_too_large_leaves_nothing_behind(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        assert error(await self._post(client, content=b"too long"), 413)["code"] == "too_large"
        assert _rows(files) == [] and _rows(jobs) == [] and _blob_files(test_settings) == []


class TestList:
    async def test_newest_first_and_filters(self, client: AsyncClient) -> None:
        a, b = await create_job(client, client_ref="a"), await create_job(client, client_ref="b")
        data = (await client.get("/v1/jobs", headers=auth_headers())).json()
        assert [j["id"] for j in data["data"]] == [b["id"], a["id"]] and data["next_cursor"] is None
        only = (await client.get("/v1/jobs?client_ref=a", headers=auth_headers())).json()["data"]
        assert [j["id"] for j in only] == [a["id"]]
        helpers.claim()  # the older one (same priority, claim order is by id)
        running = (await client.get("/v1/jobs?status=running", headers=auth_headers())).json()["data"]
        assert [j["id"] for j in running] == [a["id"]]

    async def test_a_page_may_be_short_even_empty_while_more_follow(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        """The scan budget bounds the rows read per request; the cursor goes on from there."""
        ids = [(await create_job(client))["id"] for _ in range(5)]
        helpers.claim()  # the oldest runs; the four newer stay queued
        monkeypatch.setattr(test_settings, "list_scan_budget", 2)
        pages: list[list[str]] = []
        url = "/v1/jobs?status=running&limit=1"
        while url:
            body = (await client.get(url, headers=auth_headers())).json()
            pages.append([j["id"] for j in body["data"]])
            url = f"/v1/jobs?status=running&limit=1&cursor={body['next_cursor']}" if body["next_cursor"] else ""
        assert pages == [[], [], [ids[0]]]

    async def test_created_after_and_before(self, client: AsyncClient) -> None:
        job = await create_job(client)
        created = job["created_at"].replace("+00:00", "Z")
        after = (await client.get("/v1/jobs?created_after=2000-01-01T00:00:00Z", headers=auth_headers())).json()
        assert [j["id"] for j in after["data"]] == [job["id"]]
        before = (await client.get(f"/v1/jobs?created_before={created}", headers=auth_headers())).json()
        assert before["data"] == []

    async def test_the_filters_compare_with_the_shown_created_at(self, client: AsyncClient, monkeypatch) -> None:
        """The id is made at a pinned time, the row is inserted later by the database's
        clock: ``created_at`` is still the id's time, so both exclusive bounds at a job's
        own ``created_at`` leave it out, and a bound just past it either side takes it in."""
        helpers.pin_id_clock(monkeypatch, datetime(2026, 6, 1, 12, 0, 0, 123456, tzinfo=UTC))
        job = await create_job(client)
        assert job["created_at"] == "2026-06-01T12:00:00.123000Z"
        assert datetime.fromisoformat(job["created_at"]) == id_time(uuid.UUID(job["id"]))

        async def listed(query: str) -> list[str]:
            resp = await client.get(f"/v1/jobs?{query}", headers=auth_headers())
            assert resp.status_code == 200, resp.text
            return [j["id"] for j in resp.json()["data"]]

        assert await listed("created_before=2026-06-01T12:00:00.123Z") == []
        assert await listed("created_after=2026-06-01T12:00:00.123Z") == []
        assert await listed("created_before=2026-06-01T12:00:00.124Z") == [job["id"]]
        assert await listed("created_after=2026-06-01T12:00:00.122Z") == [job["id"]]
        # finer bounds than the millisecond compare exactly
        assert await listed("created_before=2026-06-01T12:00:00.1231Z") == [job["id"]]
        assert await listed("created_after=2026-06-01T12:00:00.1229Z") == [job["id"]]
        assert await listed("created_after=2026-06-01T12:00:00.1231Z") == []

    async def test_times_without_an_offset_are_refused(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/jobs?created_after=2026-01-01T00:00:00", headers=auth_headers())
        assert field_codes(resp) == [("query", "created_after", "invalid_value")]

    async def test_times_with_an_offset(self, client: AsyncClient) -> None:
        job = await create_job(client)
        resp = await client.get("/v1/jobs?created_after=2000-01-01T07:00:00%2B07:00", headers=auth_headers())
        assert [j["id"] for j in resp.json()["data"]] == [job["id"]]

    @pytest.mark.parametrize("query", ["limit=0", "limit=201", "status=lost", "cursor=bad", "sort=asc"])
    async def test_bad_queries(self, client: AsyncClient, query: str) -> None:
        resp = await client.get(f"/v1/jobs?{query}", headers=auth_headers())
        assert resp.status_code in (400, 422)
        assert resp.json()["error"]["code"] in ("invalid_params", "bad_request")


class TestCancel:
    async def test_a_queued_job_is_cancelled_at_once(self, client: AsyncClient) -> None:
        job = await create_job(client)
        resp = await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
        assert resp.status_code == 200 and resp.headers["location"] == f"/v1/jobs/{job['id']}"
        body = resp.json()
        assert (body["status"], body["finished_at"] is not None) == ("cancelled", True)
        assert [r["type"] for r in _rows(outbox_events)] == ["job.cancelled"]
        # again: the same answer, nothing new
        again = await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
        assert (again.status_code, again.json()["status"]) == (200, "cancelled")
        assert len(_rows(outbox_events)) == 1
        assert _claimable() is False

    async def test_a_running_job_is_asked_to_stop(self, client: AsyncClient) -> None:
        job = await create_job(client)
        helpers.claim()
        resp = await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
        assert resp.status_code == 202
        assert (resp.json()["status"], resp.json()["cancel_requested"]) == ("running", True)
        events = (await client.get(f"/v1/jobs/{job['id']}/events", headers=auth_headers())).json()["data"]
        kinds = [e["kind"] for e in events]
        assert kinds[-1] == "cancel_requested"

    async def test_asking_again_records_nothing_more(self, client: AsyncClient) -> None:
        job = await create_job(client)
        helpers.claim()
        for _ in range(3):
            resp = await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
            assert (resp.status_code, resp.json()["cancel_requested"]) == (202, True)
        assert [e["kind"] for e in _rows(job_events)].count("cancel_requested") == 1

    async def test_a_finished_job_is_not_cancellable(self, client: AsyncClient, test_settings) -> None:
        job = await create_job(client)
        _succeed(test_settings)
        resp = await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
        assert error(resp, 409)["code"] == "job_not_cancellable"

    async def test_the_input_file_is_kept(self, client: AsyncClient) -> None:
        job = await create_job(client)
        await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
        file = (await client.get(f"/v1/files/{job['input_file_id']}", headers=auth_headers())).json()
        assert file["status"] == "ready"


def _claimable() -> bool:
    from specivo_speech.store.repos import claiming

    with begin() as conn:
        return claiming.claim_next(conn, ("inference",), claiming.Claimant(helpers.WORKER, 60)) is not None


class TestRetry:
    async def test_a_failed_job_goes_back_to_the_queue(self, client: AsyncClient) -> None:
        job = await create_job(client)
        helpers.fail(helpers.claim())
        failed = await _get(client, job["id"])
        assert (failed["status"], failed["error"]["code"], failed["error"]["retryable"]) == ("failed", "Boom", False)
        resp = await client.post(f"/v1/jobs/{job['id']}/retry", headers=auth_headers())
        assert resp.status_code == 200 and resp.headers["location"] == f"/v1/jobs/{job['id']}"
        body = resp.json()
        assert (body["status"], body["attempt"], body["error"], body["cancel_requested"]) == ("queued", 0, None, False)

    async def test_a_job_that_did_not_fail(self, client: AsyncClient) -> None:
        job = await create_job(client)
        assert error(await client.post(f"/v1/jobs/{job['id']}/retry", headers=auth_headers()), 409)["code"] == (
            "job_not_retryable"
        )

    async def test_a_failed_job_whose_file_is_gone(self, client: AsyncClient) -> None:
        job = await create_job(client)
        helpers.fail(helpers.claim())
        await client.delete(f"/v1/files/{job['input_file_id']}", headers=auth_headers())
        resp = await client.post(f"/v1/jobs/{job['id']}/retry", headers=auth_headers())
        assert error(resp, 409)["code"] == "job_not_retryable"


class TestDelete:
    async def test_removes_the_job_and_its_transcript_but_not_the_file(
        self, client: AsyncClient, test_settings
    ) -> None:
        job = await create_job(client)
        _succeed(test_settings)
        assert len(_blob_files(test_settings)) == 2
        assert (await client.delete(f"/v1/jobs/{job['id']}", headers=auth_headers())).status_code == 204
        assert _rows(jobs) == [] and _rows(transcripts) == []
        assert [p.read_bytes() for p in _blob_files(test_settings)] == [CONTENT]
        assert error(await client.get(f"/v1/jobs/{job['id']}", headers=auth_headers()), 404)["code"] == "not_found"

    async def test_an_active_job(self, client: AsyncClient) -> None:
        job = await create_job(client)
        assert error(await client.delete(f"/v1/jobs/{job['id']}", headers=auth_headers()), 409)["code"] == (
            "job_active"
        )

    async def test_the_delete_itself_is_conditional_on_the_status(self, client: AsyncClient, north) -> None:
        """A job that became open again between the read and the delete (a retry) stays."""
        from specivo_speech.store.repos import jobs as job_repo

        job = await create_job(client)
        helpers.claim()
        with begin() as conn:
            assert job_repo.delete(conn, north.context, uuid.UUID(job["id"])) is False
        assert len(_rows(jobs)) == 1


class TestEvents:
    async def test_after_id_and_cursor(self, client: AsyncClient, north) -> None:
        from specivo_speech.store.repos import job_events

        job = await create_job(client)
        with begin() as conn:
            for kind in ("claimed", "transcribing", "succeeded"):
                job_events.add(conn, north.context, uuid.UUID(job["id"]), kind)
        url = f"/v1/jobs/{job['id']}/events"
        everything = (await client.get(url, headers=auth_headers())).json()["data"]
        assert [e["kind"] for e in everything] == ["created", "claimed", "transcribing", "succeeded"]
        later = (await client.get(f"{url}?after_id={everything[1]['id']}", headers=auth_headers())).json()["data"]
        assert later == everything[2:]
        first = (await client.get(f"{url}?limit=3", headers=auth_headers())).json()
        rest = (await client.get(f"{url}?limit=3&cursor={first['next_cursor']}", headers=auth_headers())).json()
        assert first["data"] + rest["data"] == everything and rest["next_cursor"] is None

    async def test_cursor_and_after_id_together(self, client: AsyncClient) -> None:
        job = await create_job(client)
        url = f"/v1/jobs/{job['id']}/events"
        first = (await client.get(f"{url}?limit=1", headers=auth_headers())).json()
        cursor = first["next_cursor"] or "x"
        assert (await client.get(f"{url}?cursor={cursor}&after_id=1", headers=auth_headers())).status_code == 400


class TestTranscript:
    async def test_not_ready_while_queued(self, client: AsyncClient) -> None:
        job = await create_job(client)
        resp = await client.get(f"/v1/jobs/{job['id']}/transcript", headers=auth_headers())
        found = error(resp, 409)
        assert (found["code"], found["retryable"]) == ("transcript_not_ready", True)
        assert int(resp.headers["retry-after"]) > 0

    async def test_unavailable_when_failed(self, client: AsyncClient) -> None:
        job = await create_job(client)
        helpers.fail(helpers.claim())
        resp = await client.get(f"/v1/jobs/{job['id']}/transcript", headers=auth_headers())
        assert (error(resp, 409)["code"], "retry-after" in resp.headers) == ("transcript_unavailable", False)

    async def test_the_document_by_job_and_by_id(self, client: AsyncClient, test_settings) -> None:
        job = await create_job(client)
        transcript_id = _succeed(test_settings)
        done = await _get(client, job["id"])
        assert (done["status"], done["result"]["transcript_id"]) == ("succeeded", str(transcript_id))
        assert done["result"]["output_file_ids"] is None  # a conversion's (added in 0.2.0)
        by_job = await client.get(f"/v1/jobs/{job['id']}/transcript", headers=auth_headers())
        by_id = await client.get(f"/v1/transcripts/{transcript_id}", headers=auth_headers())
        assert by_job.status_code == by_id.status_code == 200
        assert by_job.content == by_id.content
        document = Transcript.model_validate_json(by_job.content)
        assert document.segments[0].text == "Good evening."

    async def test_the_result_shows_when_the_transcript_expires(self, client: AsyncClient, test_settings) -> None:
        """``result.transcript_expires_at`` (added in 0.3.0): the transcript row's expiry while
        it is live, on the job, in the list and on a replayed create; null once it is gone."""
        file = await upload(client)
        options = {"retention": {"source": "keep", "transcript_days": 3}}
        once = {**auth_headers(), "Idempotency-Key": "transcript-expiry-1"}
        resp = await transcribe(client, file["id"], headers=once, **options)
        assert resp.status_code == 202, resp.text
        job = resp.json()
        transcript_id = _succeed(test_settings)
        [row] = _rows(transcripts, id=transcript_id)
        done = await _get(client, job["id"])
        shown = datetime.fromisoformat(done["result"]["transcript_expires_at"])
        assert shown == row["expires_at"]
        # created_at is the time in the id (whole milliseconds); expires_at the clock's
        assert abs(shown - row["created_at"] - timedelta(days=3)) < timedelta(minutes=5)
        listed = (await client.get("/v1/jobs", headers=auth_headers())).json()["data"]
        assert [j["result"] for j in listed if j["id"] == job["id"]] == [done["result"]]
        replayed = await transcribe(client, file["id"], headers=once, **options)
        assert replayed.json()["result"] == done["result"]

        assert (await client.delete(f"/v1/transcripts/{transcript_id}", headers=auth_headers())).status_code == 204
        gone = await _get(client, job["id"])
        assert (gone["result"]["transcript_id"], gone["result"]["transcript_expires_at"]) == (str(transcript_id), None)

    async def test_views(self, client: AsyncClient, test_settings) -> None:
        await create_job(client)
        transcript_id = _succeed(test_settings)
        url = f"/v1/transcripts/{transcript_id}"
        no_words = (await client.get(f"{url}?words=false", headers=auth_headers())).json()
        assert no_words["segments"][0]["words"] is None
        outside = (await client.get(f"{url}?from_ms=5000", headers=auth_headers())).json()
        assert outside["segments"] == []

    async def test_the_whole_document_is_streamed_with_its_length(self, client: AsyncClient, test_settings) -> None:
        await create_job(client)
        transcript_id = _succeed(test_settings)
        (row,) = _rows(transcripts)
        assert row["blob_key"].endswith(".json.zst") and row["bytes"] < row["json_bytes"] + 64
        resp = await client.get(f"/v1/transcripts/{transcript_id}", headers=auth_headers())
        assert int(resp.headers["content-length"]) == row["json_bytes"] == len(resp.content)
        assert resp.headers["content-type"] == "application/json"
        assert_valid(resp.json())

    @pytest.mark.parametrize(
        ("fmt", "media_type", "body"),
        [
            ("vtt", "text/vtt; charset=utf-8", "WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nGood evening.\n"),
            ("srt", "application/x-subrip; charset=utf-8", "1\n00:00:01,000 --> 00:00:02,500\nGood evening.\n"),
            ("txt", "text/plain; charset=utf-8", "[00:00:01]\nGood evening.\n"),
        ],
    )
    async def test_exports(self, client: AsyncClient, test_settings, fmt: str, media_type: str, body: str) -> None:
        job = await create_job(client)
        transcript_id = _succeed(test_settings)
        resp = await client.get(f"/v1/transcripts/{transcript_id}?format={fmt}", headers=auth_headers())
        assert resp.status_code == 200, resp.text
        assert (resp.headers["content-type"], resp.text) == (media_type, body)
        by_job = await client.get(f"/v1/jobs/{job['id']}/transcript?format={fmt}", headers=auth_headers())
        assert by_job.text == body

    async def test_export_options_and_a_time_range(self, client: AsyncClient, test_settings) -> None:
        await create_job(client)
        speakers = [
            RecSegment(0, 1000, 2000, "Hello there.", speaker="SPK_A", language="en"),
            RecSegment(0, 2000, 3000, "Hi.", speaker="SPK_B", language="en"),
        ]
        transcript_id = helpers.succeed(helpers.claim(), helpers.store_of(test_settings), speakers)
        url = f"/v1/transcripts/{transcript_id}"
        vtt = (await client.get(f"{url}?format=vtt", headers=auth_headers())).text
        assert "<v Speaker 1>Hello there.</v>" in vtt and "<v Speaker 2>Hi.</v>" in vtt
        plain = (await client.get(f"{url}?format=vtt&speakers=false", headers=auth_headers())).text
        assert "<v " not in plain
        txt = (await client.get(f"{url}?format=txt&timestamps=false&from_ms=2000", headers=auth_headers())).text
        assert txt == "Speaker 2: Hi.\n"
        resp = await client.get(f"{url}?format=srt&max_cue_ms=10", headers=auth_headers())
        assert error(resp, 422)["code"] == "invalid_params"

    async def test_renders_are_cached_and_bounded_per_tenant(
        self, client: AsyncClient, test_settings, north, monkeypatch
    ) -> None:
        from specivo_speech.api.v1.services import transcripts as service

        renders: list[str] = []
        real = service.render
        monkeypatch.setattr(service, "render", lambda *args: renders.append("x") or real(*args))
        await create_job(client)
        transcript_id = _succeed(test_settings)
        url = f"/v1/transcripts/{transcript_id}?format=srt"
        first = await client.get(url, headers=auth_headers())
        again = await client.get(url, headers=auth_headers())
        assert first.text == again.text and renders == ["x"]  # the second came from the cache
        monkeypatch.setitem(service.RENDERS.active, north.id, test_settings.transcript_renders_per_tenant)
        resp = await client.get(f"{url}&speakers=false", headers=auth_headers())
        found = error(resp, 503)
        assert (found["code"], found["retryable"], resp.headers["retry-after"]) == ("busy", True, "1")
        assert (await client.get(url, headers=auth_headers())).status_code == 200  # cached: no render needed

    async def test_the_render_cache_is_off_at_zero(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        from specivo_speech.api.v1.services import transcripts as service

        monkeypatch.setattr(test_settings, "transcript_render_cache_mb", 0)
        renders: list[str] = []
        real = service.render
        monkeypatch.setattr(service, "render", lambda *args: renders.append("x") or real(*args))
        await create_job(client)
        transcript_id = _succeed(test_settings)
        for _ in range(2):
            assert (await client.get(f"/v1/transcripts/{transcript_id}?format=txt", headers=auth_headers())).is_success
        assert renders == ["x", "x"]

    async def test_renders_are_bounded_per_process(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        from specivo_speech.api.v1.services import transcripts as service

        monkeypatch.setattr(test_settings, "blob_io_threads", 4)  # one render at a time in the process
        await create_job(client)
        transcript_id = _succeed(test_settings)
        monkeypatch.setitem(service.RENDERS.active, uuid.uuid4(), 1)  # another tenant's render
        resp = await client.get(f"/v1/transcripts/{transcript_id}?format=vtt", headers=auth_headers())
        assert error(resp, 503)["code"] == "busy"

    async def test_a_transcript_too_large_to_render_is_413(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        monkeypatch.setattr(test_settings, "transcript_render_max_mb", 1)
        await create_job(client)
        transcript_id = _succeed(test_settings)
        with guard.unguarded(), begin() as conn:
            conn.execute(update(transcripts).values(json_bytes=2 * 1024 * 1024))
        url = f"/v1/transcripts/{transcript_id}"
        found = error(await client.get(f"{url}?format=srt", headers=auth_headers()), 413)
        assert (found["code"], found["details"]["max_bytes"]) == ("too_large", 1024 * 1024)
        assert error(await client.get(f"{url}?words=false", headers=auth_headers()), 413)["code"] == "too_large"

    async def test_a_warm_cache_is_not_read_across_tenants(self, client: AsyncClient, test_settings) -> None:
        await create_job(client)
        transcript_id = _succeed(test_settings)
        url = f"/v1/transcripts/{transcript_id}?format=vtt"
        assert (await client.get(url, headers=auth_headers())).status_code == 200
        assert error(await client.get(url, headers=other_headers()), 404)["code"] == "not_found"

    async def test_a_missing_blob_is_404(self, client: AsyncClient, test_settings) -> None:
        await create_job(client)
        transcript_id = _succeed(test_settings)
        (row,) = _rows(transcripts)
        helpers.store_of(test_settings).delete(row["blob_key"])
        resp = await client.get(f"/v1/transcripts/{transcript_id}", headers=auth_headers())
        assert error(resp, 404)["code"] == "not_found"


class TestTenantIsolation:
    """Another tenant's job is "not found", exactly like an unknown id."""

    @pytest.mark.parametrize(
        ("method", "suffix"),
        [
            ("get", ""),
            ("get", "/transcript"),
            ("get", "/events"),
            ("post", "/retry"),
            ("post", "/cancel"),
            ("delete", ""),
        ],
    )
    async def test_another_tenants_job_is_404(self, client: AsyncClient, method: str, suffix: str) -> None:
        job = await create_job(client)
        resp = await client.request(method, f"/v1/jobs/{job['id']}{suffix}", headers=other_headers())
        assert error(resp, 404)["code"] == "not_found"

    async def test_another_tenants_transcript_is_404(self, client: AsyncClient, test_settings) -> None:
        await create_job(client)
        transcript_id = _succeed(test_settings)
        resp = await client.get(f"/v1/transcripts/{transcript_id}", headers=other_headers())
        assert error(resp, 404)["code"] == "not_found"

    async def test_lists_are_per_tenant(self, client: AsyncClient) -> None:
        await create_job(client)
        assert (await client.get("/v1/jobs", headers=other_headers())).json()["data"] == []


class TestBlobStore:
    async def test_blob_calls_run_off_the_event_loop(self, client: AsyncClient, test_settings) -> None:
        import asyncio

        from specivo_speech.api.blobs import get_blob_store
        from specivo_speech.api.main import app
        from specivo_speech.blob.local import LocalBlobStore

        calls: list[str] = []

        class OffLoopStore(LocalBlobStore):
            def _check(self, name: str) -> None:
                with pytest.raises(RuntimeError):
                    asyncio.get_running_loop()  # a worker thread has no running loop
                calls.append(name)

            def _put(self, key, source):
                self._check("put")
                return super()._put(key, source)

            def _open(self, key):
                self._check("open")
                return super()._open(key)

            def _delete(self, key):
                self._check("delete")
                super()._delete(key)

        store = OffLoopStore(test_settings.blob_local_dir)
        app.dependency_overrides[get_blob_store] = lambda: store
        job = await create_job(client)
        transcript_id = await asyncio.to_thread(helpers.succeed, helpers.claim(), store)
        for query in ("", "?words=false"):
            resp = await client.get(f"/v1/transcripts/{transcript_id}{query}", headers=auth_headers())
            assert resp.status_code == 200
        assert (await client.delete(f"/v1/jobs/{job['id']}", headers=auth_headers())).status_code == 204
        assert calls.count("put") == 2 and calls.count("open") >= 2 and calls.count("delete") == 1

    async def test_the_streamed_transcript_is_closed_after_the_response(
        self, client: AsyncClient, test_settings
    ) -> None:
        import io

        from specivo_speech.api.blobs import get_blob_store
        from specivo_speech.api.main import app
        from specivo_speech.blob.local import LocalBlobStore

        opened: list[io.BytesIO] = []

        class TrackingStore(LocalBlobStore):
            def _open(self, key):
                with super()._open(key) as real:
                    stream = io.BytesIO(real.read())
                opened.append(stream)
                return stream

        store = TrackingStore(test_settings.blob_local_dir)
        app.dependency_overrides[get_blob_store] = lambda: store
        await create_job(client)
        transcript_id = helpers.succeed(helpers.claim(), store)
        opened.clear()  # the submit read the head of the recording
        assert (await client.get(f"/v1/transcripts/{transcript_id}", headers=auth_headers())).status_code == 200
        assert len(opened) == 1 and opened[0].closed
