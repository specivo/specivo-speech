"""Tests for file endpoints."""

import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient

from tests.conftest import auth_headers, create_queue, upload_file


class TestUploadFile:
    async def test_upload_file(self, client: AsyncClient):
        await create_queue(client, "upload-q", language="th")
        result = await upload_file(client, "upload-q", filename="lesson.mp3")

        assert result["status"] == "pending"
        assert result["original_name"] == "lesson.mp3"
        assert result["queue_name"] == "upload-q"
        assert result["queue_status"] == "active"
        assert result["file_size_bytes"] > 0
        assert result["position"] == 0

    async def test_upload_auto_creates_queue(self, client: AsyncClient):
        result = await upload_file(client, "auto-created-q")

        assert result["queue_name"] == "auto-created-q"
        assert result["queue_status"] == "active"

    async def test_upload_preserves_extension(self, client: AsyncClient):
        result = await upload_file(client, "ext-q", filename="video.mp4")
        file_resp = await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        assert file_resp.json()["stored_path"].endswith(".mp4")

    async def test_upload_with_language(self, client: AsyncClient):
        result = await upload_file(client, "lang-q", language="en")
        file_resp = await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        assert file_resp.json()["language"] == "en"

    async def test_dual_lang_is_gone(self, client: AsyncClient):
        result = await upload_file(client, "mixed-q", language="th", dual_lang="th,en")
        body = (await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())).json()
        assert "dual_lang" not in body
        assert body["language"] == "th"

    async def test_recording_time_is_not_parsed_from_the_file_name(self, client: AsyncClient):
        result = await upload_file(client, "rec-q", filename="20260801040304.m4a")
        body = (await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())).json()
        assert body["recording_datetime"] is None

    async def test_recording_time_from_the_form(self, client: AsyncClient):
        result = await upload_file(client, "rec-q2", recording_datetime="2026-08-01T04:03:04+07:00")
        body = (await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())).json()
        sent = datetime(2026, 8, 1, 4, 3, 4, tzinfo=timezone(timedelta(hours=7)))
        assert datetime.fromisoformat(body["recording_datetime"]) == sent

    async def test_upload_with_no_diarize(self, client: AsyncClient):
        result = await upload_file(client, "nodiar-q", no_diarize="true")
        file_resp = await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        assert file_resp.json()["no_diarize"] is True

    async def test_upload_increments_position(self, client: AsyncClient):
        await create_queue(client, "pos-q")
        f1 = await upload_file(client, "pos-q", filename="first.mp3")
        f2 = await upload_file(client, "pos-q", filename="second.mp3")
        f3 = await upload_file(client, "pos-q", filename="third.mp3")

        assert f1["position"] == 0
        assert f2["position"] == 1
        assert f3["position"] == 2

    async def test_upload_creates_log_entry(self, client: AsyncClient):
        result = await upload_file(client, "log-q")
        resp = await client.get(f"/api/v1/files/{result['file_id']}/logs", headers=auth_headers())
        logs = resp.json()
        assert len(logs) == 1
        assert logs[0]["event"] == "file_uploaded"
        assert logs[0]["level"] == "info"
        assert logs[0]["data"]["original_name"] == "test.mp3"


class TestGetFile:
    async def test_get_file(self, client: AsyncClient):
        result = await upload_file(client, "get-file-q")
        resp = await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == result["file_id"]
        assert data["status"] == "pending"

    async def test_get_file_inherits_queue_language(self, client: AsyncClient):
        await create_queue(client, "inherit-q", language="th", quality="turbo")
        result = await upload_file(client, "inherit-q")

        resp = await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        data = resp.json()
        # File has no language set, should inherit from queue
        assert data["language"] == "th"
        assert data["quality"] == "turbo"

    async def test_get_file_override_beats_queue(self, client: AsyncClient):
        await create_queue(client, "override-q", language="th")
        result = await upload_file(client, "override-q", language="en")

        resp = await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        assert resp.json()["language"] == "en"

    async def test_get_file_not_found(self, client: AsyncClient):
        resp = await client.get(f"/api/v1/files/{uuid.uuid4()}", headers=auth_headers())
        assert resp.status_code == 404


class TestGetTranscript:
    async def test_transcript_not_available(self, client: AsyncClient):
        result = await upload_file(client, "no-transcript-q")
        resp = await client.get(f"/api/v1/files/{result['file_id']}/transcript", headers=auth_headers())
        assert resp.status_code == 404
        assert "not yet available" in resp.json()["detail"]

    async def test_transcript_file_not_found(self, client: AsyncClient):
        resp = await client.get(f"/api/v1/files/{uuid.uuid4()}/transcript", headers=auth_headers())
        assert resp.status_code == 404

    async def test_transcript_json_default(self, client: AsyncClient, db_session):
        """Transcript endpoint returns JSON by default when file is .json."""
        result = await upload_file(client, "json-transcript-q")
        file_id = result["file_id"]

        # Create a JSON transcript on disk and set transcript_path in DB
        transcript_data = {
            "v": 1,
            "meta": {"file_id": file_id, "original_name": "test.mp3"},
            "segments": [{"id": 0, "text": "hello"}],
            "words": None,
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix=f"{file_id}_", delete=False) as f:
            json.dump(transcript_data, f)
            transcript_path = f.name

        try:
            from sqlalchemy import text as sql_text

            await db_session.execute(
                sql_text("UPDATE files SET transcript_path = :path, status = 'completed' WHERE id = :fid"),
                {"path": transcript_path, "fid": file_id},
            )
            await db_session.commit()

            resp = await client.get(f"/api/v1/files/{file_id}/transcript", headers=auth_headers())
            assert resp.status_code == 200
            assert "application/json" in resp.headers["content-type"]
            body = resp.json()
            assert body["v"] == 1
        finally:
            os.unlink(transcript_path)

    async def test_transcript_md_format(self, client: AsyncClient, db_session):
        """Transcript endpoint returns markdown when ?format=md."""
        result = await upload_file(client, "md-transcript-q")
        file_id = result["file_id"]

        transcript_data = {
            "v": 1,
            "meta": {
                "file_id": file_id,
                "original_name": "test.mp3",
                "duration_secs": 60.0,
                "detected_language": "en",
                "transcribed_at": "2026-03-01T14:30:00Z",
                "model_name": "large-v3",
                "no_diarize": True,
                "speaker_stats": {"count": 0, "speakers": {}},
            },
            "segments": [{"id": 0, "text": "hello world"}],
            "words": None,
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix=f"{file_id}_", delete=False) as f:
            json.dump(transcript_data, f)
            transcript_path = f.name

        try:
            from sqlalchemy import text as sql_text

            await db_session.execute(
                sql_text("UPDATE files SET transcript_path = :path, status = 'completed' WHERE id = :fid"),
                {"path": transcript_path, "fid": file_id},
            )
            await db_session.commit()

            resp = await client.get(f"/api/v1/files/{file_id}/transcript?format=md", headers=auth_headers())
            assert resp.status_code == 200
            assert "text/markdown" in resp.headers["content-type"]
            body = resp.text
            assert "# test" in body
            assert "hello world" in body
        finally:
            os.unlink(transcript_path)


class TestDeleteFile:
    async def test_delete_file(self, client: AsyncClient):
        result = await upload_file(client, "del-file-q")
        resp = await client.delete(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        assert resp.status_code == 204

        resp2 = await client.get(f"/api/v1/files/{result['file_id']}", headers=auth_headers())
        assert resp2.status_code == 404

    async def test_delete_file_not_found(self, client: AsyncClient):
        resp = await client.delete(f"/api/v1/files/{uuid.uuid4()}", headers=auth_headers())
        assert resp.status_code == 404


class TestTranscriptVersions:
    _V2 = {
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

    async def _with_transcript(self, client, db_session, data):
        result = await upload_file(client, f"v-q-{uuid.uuid4().hex[:6]}")
        file_id = result["file_id"]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            path = f.name
        from sqlalchemy import text as sql_text

        await db_session.execute(
            sql_text("UPDATE files SET transcript_path = :p, status = 'completed' WHERE id = :fid"),
            {"p": path, "fid": file_id},
        )
        await db_session.commit()
        return file_id, path

    async def test_stored_v2_served_as_is(self, client, db_session):
        file_id, path = await self._with_transcript(client, db_session, self._V2)
        try:
            body = (await client.get(f"/api/v1/files/{file_id}/transcript", headers=auth_headers())).json()
            assert body["v"] == 2
            assert len(body["segments"][0]["words"]) == 2
        finally:
            os.unlink(path)

    async def test_version_1_is_not_offered(self, client, db_session):
        file_id, path = await self._with_transcript(client, db_session, self._V2)
        try:
            body = (await client.get(f"/api/v1/files/{file_id}/transcript?v=1", headers=auth_headers())).json()
            assert body["v"] == 2
            assert "words" not in body
        finally:
            os.unlink(path)

    async def test_words_false_omits_words(self, client, db_session):
        file_id, path = await self._with_transcript(client, db_session, self._V2)
        try:
            body = (await client.get(f"/api/v1/files/{file_id}/transcript?words=false", headers=auth_headers())).json()
            assert "words" not in body["segments"][0]
            assert body["segments"][0]["text_raw"] == "good evening"
        finally:
            os.unlink(path)
