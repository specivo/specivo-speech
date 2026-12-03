"""Deleting a queue or a file: the database cascades, the disk is cleaned.

Regression: the ORM used to null files.queue_id / segments.file_id (NOT NULL) before the
database's ON DELETE CASCADE could act, so deleting a queue with files gave a 500.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from specivo_speech.api.main import app
from specivo_speech.core.settings import get_settings
from tests.conftest import auth_headers, create_queue, get_test_settings, upload_file


@pytest.fixture
def samples_dir(tmp_path, client):
    d = tmp_path / "samples"
    app.dependency_overrides[get_settings] = lambda: get_test_settings().model_copy(update={"samples_dir": str(d)})
    return d


async def _file_with_everything(client, db_session, samples_dir: Path, tmp_path: Path) -> dict:
    """A queue with one uploaded file that has segments (with words), logs, a speaker
    sample row and its clip, and a transcript on disk."""
    q = await create_queue(client)
    f = await upload_file(client, q["name"])
    fid = f["file_id"]
    transcript = tmp_path / f"{fid}.json"
    transcript.write_text("{}")
    clip_dir = samples_dir / fid
    clip_dir.mkdir(parents=True)
    (clip_dir / "SPEAKER_00_0.mp3").write_bytes(b"x")
    words = [{"w": "hello", "start": 0.0, "end": 0.5, "conf": None}]
    await db_session.execute(
        text("UPDATE files SET status = 'completed', transcript_path = :t WHERE id = :id"),
        {"t": str(transcript), "id": fid},
    )
    await db_session.execute(
        text(
            "INSERT INTO segments (file_id, position, start_sec, end_sec, text, word_count, words) "
            "VALUES (:id, 0, 0, 0.5, 'hello', 1, CAST(:w AS jsonb))"
        ),
        {"id": fid, "w": json.dumps(words)},
    )
    await db_session.execute(
        text(
            "INSERT INTO speaker_samples (file_id, speaker_label, sample_index, stored_path, "
            "start_sec, end_sec, duration_sec) VALUES (:id, 'SPEAKER_00', 0, :p, 0, 1, 1)"
        ),
        {"id": fid, "p": str(clip_dir / "SPEAKER_00_0.mp3")},
    )
    await db_session.commit()
    stored = (await db_session.execute(text("SELECT stored_path FROM files WHERE id = :id"), {"id": fid})).scalar_one()
    return {"queue": q, "file_id": fid, "stored": Path(stored), "transcript": transcript, "clip_dir": clip_dir}


async def _count(db_session, table: str, file_id: str) -> int:
    return (
        await db_session.execute(text(f"SELECT count(*) FROM {table} WHERE file_id = :id"), {"id": file_id})
    ).scalar_one()


async def test_delete_queue_cascades_and_cleans_disk(client, db_session, samples_dir, tmp_path):
    x = await _file_with_everything(client, db_session, samples_dir, tmp_path)
    assert x["stored"].exists()

    resp = await client.delete(f"/api/v1/queues/{x['queue']['id']}", headers=auth_headers())

    assert resp.status_code == 204, resp.text
    fid = x["file_id"]
    assert (await db_session.execute(text("SELECT count(*) FROM files WHERE id = :id"), {"id": fid})).scalar_one() == 0
    assert await _count(db_session, "segments", fid) == 0
    assert await _count(db_session, "speaker_samples", fid) == 0
    assert await _count(db_session, "logs", fid) == 0  # ON DELETE SET NULL: no longer linked
    assert (
        await db_session.execute(text("SELECT count(*) FROM logs WHERE event = 'file_uploaded' AND file_id IS NULL"))
    ).scalar_one() >= 1  # the log rows stay, unlinked
    assert not x["stored"].exists()
    assert not x["transcript"].exists()
    assert not x["clip_dir"].exists()


async def test_delete_file_with_segments(client, db_session, samples_dir, tmp_path):
    x = await _file_with_everything(client, db_session, samples_dir, tmp_path)

    resp = await client.delete(f"/api/v1/files/{x['file_id']}", headers=auth_headers())

    assert resp.status_code == 204, resp.text
    assert await _count(db_session, "segments", x["file_id"]) == 0
    assert await _count(db_session, "speaker_samples", x["file_id"]) == 0
    assert not x["stored"].exists() and not x["transcript"].exists()
    assert not x["clip_dir"].exists()
    queue = await client.get(f"/api/v1/queues/{x['queue']['id']}", headers=auth_headers())
    assert queue.status_code == 200 and queue.json()["files"] == []
