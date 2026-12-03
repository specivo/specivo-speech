"""POST /api/v1/files/{id}/retry: put a failed file back in its queue."""

from __future__ import annotations

import uuid

import psycopg2
from sqlalchemy import text

from specivo_speech.core import keys
from tests.conftest import TEST_PG_DSN, auth_headers, create_queue, upload_file


async def _fail(db_session, file_id: str, retry_count: int = 3) -> None:
    await db_session.execute(
        text(
            "UPDATE files SET status = 'failed', retry_count = :n, error_message = 'boom', "
            "next_attempt_at = NOW() WHERE id = :id"
        ),
        {"id": file_id, "n": retry_count},
    )
    await db_session.commit()


async def test_retry_puts_a_failed_file_back(client, db_session):
    q = await create_queue(client)
    f = await upload_file(client, q["name"])
    await _fail(db_session, f["file_id"])

    resp = await client.post(f"/api/v1/files/{f['file_id']}/retry", headers=auth_headers())

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "pending"
    assert body["retry_count"] == 0
    assert body["error_message"] is None
    assert body["next_attempt_at"] is None
    logs = (await client.get(f"/api/v1/files/{f['file_id']}/logs", headers=auth_headers())).json()
    retry = next(e for e in logs if e["event"] == "file_retry")
    assert retry["data"]["previous_retry_count"] == 3
    assert retry["data"]["previous_error"] == "boom"


async def test_retry_reopens_a_completed_queue(client, db_session):
    q = await create_queue(client)
    f = await upload_file(client, q["name"])
    await _fail(db_session, f["file_id"])
    await db_session.execute(
        text("UPDATE queues SET status = 'completed', completed_at = NOW() WHERE id = :id"), {"id": q["id"]}
    )
    await db_session.commit()

    resp = await client.post(f"/api/v1/files/{f['file_id']}/retry", headers=auth_headers())
    assert resp.status_code == 200

    queue = (await client.get(f"/api/v1/queues/{q['id']}", headers=auth_headers())).json()
    assert queue["status"] == "active"
    assert queue["completed_at"] is None


async def test_retry_keeps_a_paused_queue_paused(client, db_session):
    q = await create_queue(client)
    f = await upload_file(client, q["name"])
    await _fail(db_session, f["file_id"])
    await client.patch(f"/api/v1/queues/{q['id']}", json={"status": "paused"}, headers=auth_headers())

    assert (await client.post(f"/api/v1/files/{f['file_id']}/retry", headers=auth_headers())).status_code == 200
    queue = (await client.get(f"/api/v1/queues/{q['id']}", headers=auth_headers())).json()
    assert queue["status"] == "paused"


async def test_retry_of_a_file_that_is_not_failed_is_a_conflict(client):
    q = await create_queue(client)
    f = await upload_file(client, q["name"])

    resp = await client.post(f"/api/v1/files/{f['file_id']}/retry", headers=auth_headers())
    assert resp.status_code == 409
    assert "pending" in resp.json()["detail"]


async def test_retry_of_an_unknown_file_is_404(client):
    resp = await client.post(f"/api/v1/files/{uuid.uuid4()}/retry", headers=auth_headers())
    assert resp.status_code == 404


async def test_retry_needs_the_batch_scope(unauth_client, client, db_session):
    q = await create_queue(client)
    f = await upload_file(client, q["name"])
    await _fail(db_session, f["file_id"])
    conn = psycopg2.connect(TEST_PG_DSN)
    try:
        reader = keys.create_client(conn, "reader", ["read"])
        writer = keys.create_client(conn, "writer", ["batch"])
    finally:
        conn.close()

    url = f"/api/v1/files/{f['file_id']}/retry"
    assert (await unauth_client.post(url)).status_code == 401
    assert (await unauth_client.post(url, headers={"Authorization": f"Bearer {reader}"})).status_code == 403
    assert (await unauth_client.post(url, headers={"Authorization": f"Bearer {writer}"})).status_code == 200


# --- a reused queue name: files added after the queue completed -------------------


async def test_upload_to_a_completed_queue_reopens_it(client, db_session):
    q = await create_queue(client)
    await upload_file(client, q["name"])
    await db_session.execute(text("UPDATE files SET status = 'completed' WHERE queue_id = :id"), {"id": q["id"]})
    await db_session.execute(
        text("UPDATE queues SET status = 'completed', completed_at = NOW() WHERE id = :id"), {"id": q["id"]}
    )
    await db_session.commit()

    f = await upload_file(client, q["name"], filename="second.mp3")
    assert f["queue_status"] == "active"

    queue = (await client.get(f"/api/v1/queues/{q['id']}", headers=auth_headers())).json()
    assert queue["status"] == "active" and queue["completed_at"] is None
    logs = (await client.get(f"/api/v1/files/{f['file_id']}/logs", headers=auth_headers())).json()
    assert any(e["event"] == "queue_reopened" for e in logs)


async def test_upload_to_a_paused_queue_keeps_it_paused(client, db_session):
    q = await create_queue(client)
    await db_session.execute(text("UPDATE queues SET status = 'paused' WHERE id = :id"), {"id": q["id"]})
    await db_session.commit()

    f = await upload_file(client, q["name"])
    assert f["queue_status"] == "paused"
