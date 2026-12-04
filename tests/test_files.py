"""The ``/api/v1/files`` routes over the jobs schema (a "file" is a transcription job)."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.tables import files, job_events, jobs, outbox_events, transcripts, usage_records
from tests import helpers
from tests.conftest import auth_headers, other_headers, upload_file

V2 = {
    "v": 2,
    "meta": {"file_id": "x", "original_name": "t.mp3", "word_timestamps": True, "punctuation": True},
    "segments": [
        {
            "id": 0,
            "start": 1.0,
            "end": 2.5,
            "text": "Good evening.",
            "text_raw": "good evening",
            "speaker": None,
            "word_count": 2,
            "words": [
                {"w": "Good", "start": 1.0, "end": 1.4, "conf": None},
                {"w": "evening.", "start": 1.6, "end": 2.5, "conf": None},
            ],
        }
    ],
}


def _file_dirs(settings) -> list[Path]:
    """The per-file directories (``t/<tenant>/files/<id>/``) of the local blob store."""
    return list(Path(settings.blob_local_dir).glob("t/*/files/*"))


def _blob_files(settings) -> list[Path]:
    """Every file under the local blob store's directory (incomplete writes included)."""
    return [p for p in Path(settings.blob_local_dir).rglob("*") if p.is_file()]


def _rows(table, **where):
    stmt = select(table)
    for name, value in where.items():
        stmt = stmt.where(table.c[name] == value)
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(stmt).mappings()]


async def _get(client: AsyncClient, job_id: str, headers=None) -> dict:
    resp = await client.get(f"/api/v1/files/{job_id}", headers=headers or auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestUpload:
    async def test_upload_queues_a_job_with_its_input_file(self, client: AsyncClient, test_settings) -> None:
        result = await upload_file(client, "lessons", filename="lesson.mp3", content=b"spoken words")
        assert result["status"] == "queued"
        assert result["original_name"] == "lesson.mp3"
        assert result["client_ref"] == "lessons"
        assert result["file_size_bytes"] == len(b"spoken words")
        (file_row,) = _rows(files, id=uuid.UUID(result["input_file_id"]))
        assert file_row["status"] == "ready"
        assert file_row["sha256"] == hashlib.sha256(b"spoken words").hexdigest()
        assert file_row["blob_key"] == f"t/{file_row['tenant_id']}/files/{file_row['id']}/content"
        assert helpers.store_of(test_settings).read_bytes(file_row["blob_key"]) == b"spoken words"

    async def test_defaults_are_resolved_at_submission(self, client: AsyncClient) -> None:
        body = await _get(client, (await upload_file(client))["file_id"])
        assert body["language"] == "auto"
        assert body["quality"] == "best"
        assert body["model"] == "whisper-large-v3"
        assert body["no_diarize"] is False
        assert body["max_attempts"] == 3

    async def test_the_tenants_default_language_applies(self, client: AsyncClient) -> None:
        result = await upload_file(client, headers=other_headers())
        assert (await _get(client, result["file_id"], other_headers()))["language"] == "th"

    async def test_form_fields_are_kept(self, client: AsyncClient) -> None:
        result = await upload_file(
            client, language="en", no_diarize="true", model="whisper-medium", diarize_method="none"
        )
        body = await _get(client, result["file_id"])
        assert (body["language"], body["no_diarize"], body["model"], body["diarize_method"]) == (
            "en",
            True,
            "whisper-medium",
            "none",
        )

    async def test_quality_alias_selects_the_model(self, client: AsyncClient) -> None:
        body = await _get(client, (await upload_file(client, quality="small"))["file_id"])
        assert body["model"] == "whisper-small"

    async def test_a_bad_model_combination_is_refused(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/api/v1/files/upload",
            data={"model": "gigaam-v4-ctc", "language": "th"},
            files={"file": ("t.mp3", b"x", "audio/mpeg")},
            headers=auth_headers(),
        )
        assert resp.status_code == 422
        assert _rows(jobs) == []

    async def _refused(self, client: AsyncClient, test_settings, headers=None, **data: str) -> str:
        resp = await client.post(
            "/api/v1/files/upload",
            data=data,
            files={"file": ("t.mp3", b"x", "audio/mpeg")},
            headers=headers or auth_headers(),
        )
        assert resp.status_code == 422, resp.text
        assert _rows(jobs) == _rows(files) == []
        assert _file_dirs(test_settings) == []
        return resp.json()["detail"]

    async def test_the_tenants_default_language_is_checked_against_the_default_model(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        """Tenant "south" defaults to Thai; a Russian-only default model cannot run it."""
        monkeypatch.setattr(test_settings, "default_model", "gigaam-v4-ctc")
        detail = await self._refused(client, test_settings, headers=other_headers())
        assert "only supports language 'ru'" in detail
        # the caller can still name a language the model supports
        assert (await upload_file(client, headers=other_headers(), language="ru"))["status"] == "queued"

    async def test_a_diarization_method_without_a_model_is_checked_against_the_default(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        monkeypatch.setattr(test_settings, "default_model", "gigaam-v4-ctc")
        detail = await self._refused(client, test_settings, diarize_method="pyannote")
        assert "diarization 'pyannote'" in detail
        monkeypatch.setattr(test_settings, "default_model", None)
        assert (await upload_file(client, diarize_method="pyannote"))["status"] == "queued"

    async def test_an_unknown_model_is_refused(self, client: AsyncClient, test_settings) -> None:
        assert "unknown model" in await self._refused(client, test_settings, model="whisper-huge-v9")

    async def test_a_model_that_is_not_enabled_is_refused(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        monkeypatch.setattr(test_settings, "enabled_models", "whisper-small")
        assert "not enabled" in await self._refused(client, test_settings, model="whisper-medium")
        assert "not enabled" in await self._refused(client, test_settings)  # the default model
        assert (await upload_file(client, model="whisper-small"))["status"] == "queued"

    async def test_a_broken_connection_at_commit_keeps_the_content(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        """Whether the rows committed is unknown: the content stays (a row may point to it)."""
        from sqlalchemy.exc import DBAPIError

        from specivo_speech.api import legacy_files

        def broken(*args, **kwargs):
            raise DBAPIError("COMMIT", {}, Exception("server closed the connection"), connection_invalidated=True)

        monkeypatch.setattr(legacy_files, "_submit", broken)
        with pytest.raises(DBAPIError):
            await client.post(
                "/api/v1/files/upload", files={"file": ("t.mp3", b"spoken", "audio/mpeg")}, headers=auth_headers()
            )
        assert [p.read_bytes() for p in _blob_files(test_settings)] == [b"spoken"]

    async def test_too_large_leaves_nothing_behind(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        resp = await client.post(
            "/api/v1/files/upload", files={"file": ("t.mp3", b"too long", "audio/mpeg")}, headers=auth_headers()
        )
        assert resp.status_code == 413
        assert _rows(files) == []
        assert _blob_files(test_settings) == []
        assert _file_dirs(test_settings) == []

    async def test_an_oversized_body_is_refused_before_it_is_parsed(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        from specivo_speech.api.upload_limits import MULTIPART_OVERHEAD

        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        resp = await client.post(
            "/api/v1/files/upload",
            files={"file": ("t.mp3", b"a" * (MULTIPART_OVERHEAD + 64), "audio/mpeg")},
            headers=auth_headers(),
        )
        assert resp.status_code == 413
        assert "Request body exceeds" in resp.json()["detail"]
        assert _rows(files) == [] and _blob_files(test_settings) == []

    async def test_upload_records_a_created_event(self, client: AsyncClient) -> None:
        result = await upload_file(client)
        events = (await client.get(f"/api/v1/files/{result['file_id']}/logs", headers=auth_headers())).json()
        assert [e["kind"] for e in events] == ["created"]


class TestTenantIsolation:
    """Another tenant's job is "not found", exactly like an unknown id."""

    @pytest.mark.parametrize(
        ("method", "suffix"),
        [("get", ""), ("get", "/transcript"), ("get", "/logs"), ("post", "/retry"), ("delete", "")],
    )
    async def test_another_tenants_job_is_404(self, client: AsyncClient, method: str, suffix: str) -> None:
        job_id = (await upload_file(client))["file_id"]
        resp = await client.request(method, f"/api/v1/files/{job_id}{suffix}", headers=other_headers())
        assert resp.status_code == 404
        unknown = await client.request(method, f"/api/v1/files/{uuid.uuid4()}{suffix}", headers=other_headers())
        assert unknown.json() == resp.json()
        assert len(_rows(jobs)) == 1


class TestTranscript:
    async def test_not_yet_available(self, client: AsyncClient) -> None:
        result = await upload_file(client)
        resp = await client.get(f"/api/v1/files/{result['file_id']}/transcript", headers=auth_headers())
        assert resp.status_code == 404
        assert "not yet available" in resp.json()["detail"]

    async def test_unknown_job(self, client: AsyncClient) -> None:
        resp = await client.get(f"/api/v1/files/{uuid.uuid4()}/transcript", headers=auth_headers())
        assert resp.status_code == 404

    async def _done(self, client: AsyncClient, test_settings) -> str:
        result = await upload_file(client)
        helpers.succeed(helpers.claim(), helpers.store_of(test_settings), V2)
        return result["file_id"]

    async def test_served_as_stored(self, client: AsyncClient, test_settings) -> None:
        job_id = await self._done(client, test_settings)
        resp = await client.get(f"/api/v1/files/{job_id}/transcript", headers=auth_headers())
        assert resp.status_code == 200
        assert "application/json" in resp.headers["content-type"]
        assert int(resp.headers["content-length"]) == len(resp.content)
        assert resp.json()["segments"][0]["words"][1]["w"] == "evening."

    async def test_words_false_omits_words(self, client: AsyncClient, test_settings) -> None:
        job_id = await self._done(client, test_settings)
        body = (await client.get(f"/api/v1/files/{job_id}/transcript?words=false", headers=auth_headers())).json()
        assert "words" not in body["segments"][0]
        assert body["segments"][0]["text_raw"] == "good evening"

    async def test_markdown(self, client: AsyncClient, test_settings) -> None:
        job_id = await self._done(client, test_settings)
        resp = await client.get(f"/api/v1/files/{job_id}/transcript?format=md", headers=auth_headers())
        assert resp.status_code == 200
        assert "text/markdown" in resp.headers["content-type"]
        assert "Good evening." in resp.text

    async def test_a_finished_job_reports_its_transcript(self, client: AsyncClient, test_settings) -> None:
        job_id = await self._done(client, test_settings)
        body = await _get(client, job_id)
        assert body["status"] == "succeeded"
        (row,) = _rows(transcripts)
        assert body["transcript_id"] == str(row["id"])
        assert row["blob_key"] == f"t/{row['tenant_id']}/transcripts/{row['id']}.json"
        assert len(_rows(usage_records)) == 1
        assert [e["type"] for e in _rows(outbox_events)] == ["job.succeeded"]


class TestDelete:
    async def test_delete_removes_rows_and_blobs(self, client: AsyncClient, test_settings) -> None:
        job_id = (await upload_file(client))["file_id"]
        helpers.succeed(helpers.claim(), helpers.store_of(test_settings), V2)
        resp = await client.delete(f"/api/v1/files/{job_id}", headers=auth_headers())
        assert resp.status_code == 204
        assert (await client.get(f"/api/v1/files/{job_id}", headers=auth_headers())).status_code == 404
        assert _rows(jobs) == _rows(files) == _rows(transcripts) == _rows(job_events) == []
        assert _blob_files(test_settings) == []
        assert _file_dirs(test_settings) == []  # no empty files/<id>/ left behind

    async def test_unknown(self, client: AsyncClient) -> None:
        assert (await client.delete(f"/api/v1/files/{uuid.uuid4()}", headers=auth_headers())).status_code == 404


class TestRetry:
    async def test_a_failed_job_goes_back_to_the_queue(self, client: AsyncClient) -> None:
        job_id = (await upload_file(client))["file_id"]
        outcome = helpers.fail(helpers.claim())
        assert outcome is not None and outcome.status == "failed"
        resp = await client.post(f"/api/v1/files/{job_id}/retry", headers=auth_headers())
        assert resp.status_code == 200
        body = resp.json()
        assert (body["status"], body["attempts"], body["error"]) == ("queued", 0, None)
        kinds = [e["kind"] for e in (await client.get(f"/api/v1/files/{job_id}/logs", headers=auth_headers())).json()]
        assert kinds[0] == "retried"

    async def test_a_job_that_did_not_fail_is_a_conflict(self, client: AsyncClient) -> None:
        job_id = (await upload_file(client))["file_id"]
        resp = await client.post(f"/api/v1/files/{job_id}/retry", headers=auth_headers())
        assert resp.status_code == 409
        assert "queued" in resp.json()["detail"]

    async def test_needs_the_batch_scope(self, client: AsyncClient, north) -> None:
        from tests.conftest import store_key

        job_id = (await upload_file(client))["file_id"]
        store_key(north, "ssk_north-read-only-key-000000000001", ["read"], name="reader")
        resp = await client.post(
            f"/api/v1/files/{job_id}/retry", headers={"Authorization": "Bearer ssk_north-read-only-key-000000000001"}
        )
        assert resp.status_code == 403


class TestBlobStore:
    """The routes reach the blob store only from worker threads, on either store."""

    async def test_a_missing_transcript_blob_is_404(self, client: AsyncClient, test_settings) -> None:
        job_id = (await upload_file(client))["file_id"]
        helpers.succeed(helpers.claim(), helpers.store_of(test_settings), V2)
        (row,) = _rows(transcripts)
        helpers.store_of(test_settings).delete(row["blob_key"])
        for query in ("", "?format=md", "?words=false"):
            resp = await client.get(f"/api/v1/files/{job_id}/transcript{query}", headers=auth_headers())
            assert (resp.status_code, resp.json()["detail"]) == (404, "Transcript file missing")

    async def test_a_failed_blob_delete_still_deletes_the_job(
        self, client: AsyncClient, test_settings, monkeypatch, caplog
    ) -> None:
        from specivo_speech.blob.local import LocalBlobStore

        job_id = (await upload_file(client))["file_id"]

        def broken(self, key):
            raise OSError("read-only file system")

        monkeypatch.setattr(LocalBlobStore, "_delete", broken)
        caplog.set_level("WARNING")
        assert (await client.delete(f"/api/v1/files/{job_id}", headers=auth_headers())).status_code == 204
        assert _rows(jobs) == _rows(files) == []
        assert any("Could not remove a blob" in r.getMessage() for r in caplog.records)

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
        job_id = (await upload_file(client))["file_id"]
        await asyncio.to_thread(helpers.succeed, helpers.claim(), store, V2)  # the worker's part
        for query in ("", "?format=md", "?words=false"):
            resp = await client.get(f"/api/v1/files/{job_id}/transcript{query}", headers=auth_headers())
            assert resp.status_code == 200
        assert (await client.delete(f"/api/v1/files/{job_id}", headers=auth_headers())).status_code == 204
        assert calls.count("put") == 2 and calls.count("open") >= 3 and calls.count("delete") == 2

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
        job_id = (await upload_file(client))["file_id"]
        helpers.succeed(helpers.claim(), store, V2)
        resp = await client.get(f"/api/v1/files/{job_id}/transcript", headers=auth_headers())
        assert resp.status_code == 200
        assert len(opened) == 1 and opened[0].closed


@pytest.mark.s3
class TestOnS3:
    async def test_upload_transcribe_fetch_delete(self, client: AsyncClient, s3_client, tmp_path) -> None:
        from specivo_speech.api.blobs import get_blob_store
        from specivo_speech.api.main import app
        from tests.conftest import make_s3_store

        store = make_s3_store(s3_client, scratch_dir=tmp_path)
        app.dependency_overrides[get_blob_store] = lambda: store
        result = await upload_file(client, content=b"spoken words")
        (file_row,) = _rows(files)
        assert store.read_bytes(file_row["blob_key"]) == b"spoken words"
        helpers.succeed(helpers.claim(), store, V2)
        resp = await client.get(f"/api/v1/files/{result['file_id']}/transcript", headers=auth_headers())
        assert resp.json()["segments"][0]["text"] == "Good evening."
        md = await client.get(f"/api/v1/files/{result['file_id']}/transcript?format=md", headers=auth_headers())
        assert "Good evening." in md.text
        assert (await client.delete(f"/api/v1/files/{result['file_id']}", headers=auth_headers())).status_code == 204
        assert list(store.list("")) == []

    async def test_too_large_leaves_nothing_in_the_bucket(
        self, client: AsyncClient, s3_client, test_settings, tmp_path, monkeypatch
    ) -> None:
        from specivo_speech.api.blobs import get_blob_store
        from specivo_speech.api.main import app
        from tests.conftest import make_s3_store

        store = make_s3_store(s3_client, scratch_dir=tmp_path)
        app.dependency_overrides[get_blob_store] = lambda: store
        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        resp = await client.post(
            "/api/v1/files/upload", files={"file": ("t.mp3", b"too long", "audio/mpeg")}, headers=auth_headers()
        )
        assert resp.status_code == 413
        assert list(store.list("")) == []
