"""Deleting a queue or a file: the database cascades, the disk is cleaned.

Regression: the ORM used to null files.queue_id (NOT NULL) before the database's
ON DELETE CASCADE could act, so deleting a queue with files gave a 500.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

from tests.conftest import auth_headers, create_queue, upload_file


async def _file_with_transcript(client, db_session, tmp_path: Path) -> dict:
    """A queue with one uploaded, completed file with logs and a transcript on disk."""
    q = await create_queue(client)
    f = await upload_file(client, q["name"])
    fid = f["file_id"]
    transcript = tmp_path / f"{fid}.json"
    transcript.write_text("{}")
    await db_session.execute(
        text("UPDATE files SET status = 'completed', transcript_path = :t WHERE id = :id"),
        {"t": str(transcript), "id": fid},
    )
    await db_session.commit()
    stored = (await db_session.execute(text("SELECT stored_path FROM files WHERE id = :id"), {"id": fid})).scalar_one()
    return {"queue": q, "file_id": fid, "stored": Path(stored), "transcript": transcript}


async def _count_files(db_session, file_id: str) -> int:
    return (await db_session.execute(text("SELECT count(*) FROM files WHERE id = :id"), {"id": file_id})).scalar_one()


async def test_delete_queue_cascades_and_cleans_disk(client, db_session, tmp_path):
    x = await _file_with_transcript(client, db_session, tmp_path)
    assert x["stored"].exists()

    resp = await client.delete(f"/api/v1/queues/{x['queue']['id']}", headers=auth_headers())

    assert resp.status_code == 204, resp.text
    fid = x["file_id"]
    assert await _count_files(db_session, fid) == 0
    linked = await db_session.execute(text("SELECT count(*) FROM logs WHERE file_id = :id"), {"id": fid})
    assert linked.scalar_one() == 0  # ON DELETE SET NULL: no longer linked
    assert (
        await db_session.execute(text("SELECT count(*) FROM logs WHERE event = 'file_uploaded' AND file_id IS NULL"))
    ).scalar_one() >= 1  # the log rows stay, unlinked
    assert not x["stored"].exists()
    assert not x["transcript"].exists()


async def test_delete_file_cleans_disk(client, db_session, tmp_path):
    x = await _file_with_transcript(client, db_session, tmp_path)

    resp = await client.delete(f"/api/v1/files/{x['file_id']}", headers=auth_headers())

    assert resp.status_code == 204, resp.text
    assert await _count_files(db_session, x["file_id"]) == 0
    assert not x["stored"].exists() and not x["transcript"].exists()
    queue = await client.get(f"/api/v1/queues/{x['queue']['id']}", headers=auth_headers())
    assert queue.status_code == 200 and queue.json()["files"] == []
