"""Tests for queue endpoints."""

import uuid

from httpx import AsyncClient

from tests.conftest import auth_headers, create_queue


class TestCreateQueue:
    async def test_create_queue(self, client: AsyncClient):
        q = await create_queue(client, "my-queue", language="th", priority=10)

        assert q["name"] == "my-queue"
        assert q["language"] == "th"
        assert q["priority"] == 10
        assert q["status"] == "active"

    async def test_create_queue_defaults(self, client: AsyncClient):
        q = await create_queue(client, "default-queue")

        assert q["priority"] == 100
        assert q["language"] is None
        assert q["quality"] is None
        assert q["no_diarize"] is None
        assert "dual_lang" not in q

    async def test_create_duplicate_queue_409(self, client: AsyncClient):
        await create_queue(client, "dup-queue")
        resp = await client.post(
            "/api/v1/queues",
            json={"name": "dup-queue"},
            headers=auth_headers(),
        )
        assert resp.status_code == 409

    async def test_post_action_is_gone(self, client: AsyncClient):
        # The field is ignored: a queue has no action that runs when it completes.
        q = await create_queue(client, "plain-queue", post_action="shutdown")
        assert "post_action" not in q
        resp = await client.patch(f"/api/v1/queues/{q['id']}", json={"post_action": "shutdown"}, headers=auth_headers())
        assert resp.status_code == 200
        assert "post_action" not in resp.json()


class TestListQueues:
    async def test_list_empty(self, client: AsyncClient):
        resp = await client.get("/api/v1/queues", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["queues"] == []
        assert data["total"] == 0

    async def test_list_with_queues(self, client: AsyncClient):
        await create_queue(client, "q1", priority=50)
        await create_queue(client, "q2", priority=10)

        resp = await client.get("/api/v1/queues", headers=auth_headers())
        data = resp.json()
        assert data["total"] == 2
        # Sorted by priority asc
        assert data["queues"][0]["name"] == "q2"
        assert data["queues"][1]["name"] == "q1"

    async def test_list_includes_file_counts(self, client: AsyncClient):
        from tests.conftest import upload_file

        await create_queue(client, "counted-queue")
        await upload_file(client, "counted-queue")
        await upload_file(client, "counted-queue", filename="two.mp3")

        resp = await client.get("/api/v1/queues", headers=auth_headers())
        q = resp.json()["queues"][0]
        assert q["file_counts"]["pending"] == 2


class TestGetQueue:
    async def test_get_queue(self, client: AsyncClient):
        q = await create_queue(client, "get-me")
        resp = await client.get(f"/api/v1/queues/{q['id']}", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "get-me"
        assert "files" in data
        assert "file_counts" in data

    async def test_get_queue_not_found(self, client: AsyncClient):
        fake_id = uuid.uuid4()
        resp = await client.get(f"/api/v1/queues/{fake_id}", headers=auth_headers())
        assert resp.status_code == 404

    async def test_get_queue_with_files_ordered(self, client: AsyncClient):
        from tests.conftest import upload_file

        await create_queue(client, "ordered-q")
        await upload_file(client, "ordered-q", filename="first.mp3")
        await upload_file(client, "ordered-q", filename="second.mp3")

        q_resp = await client.get("/api/v1/queues", headers=auth_headers())
        q_id = q_resp.json()["queues"][0]["id"]
        resp = await client.get(f"/api/v1/queues/{q_id}", headers=auth_headers())
        files = resp.json()["files"]

        assert len(files) == 2
        assert files[0]["original_name"] == "first.mp3"
        assert files[0]["position"] == 0
        assert files[1]["original_name"] == "second.mp3"
        assert files[1]["position"] == 1


class TestUpdateQueue:
    async def test_patch_queue_status(self, client: AsyncClient):
        q = await create_queue(client, "patch-me")
        resp = await client.patch(
            f"/api/v1/queues/{q['id']}",
            json={"status": "paused"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "paused"

    async def test_patch_queue_priority(self, client: AsyncClient):
        q = await create_queue(client, "priority-q")
        resp = await client.patch(
            f"/api/v1/queues/{q['id']}",
            json={"priority": 5},
            headers=auth_headers(),
        )
        assert resp.json()["priority"] == 5

    async def test_patch_queue_language(self, client: AsyncClient):
        q = await create_queue(client, "lang-q")
        resp = await client.patch(
            f"/api/v1/queues/{q['id']}",
            json={"language": "th"},
            headers=auth_headers(),
        )
        assert resp.json()["language"] == "th"

    async def test_patch_queue_not_found(self, client: AsyncClient):
        resp = await client.patch(
            f"/api/v1/queues/{uuid.uuid4()}",
            json={"status": "paused"},
            headers=auth_headers(),
        )
        assert resp.status_code == 404

    async def test_patch_empty_body(self, client: AsyncClient):
        q = await create_queue(client, "empty-patch")
        resp = await client.patch(
            f"/api/v1/queues/{q['id']}",
            json={},
            headers=auth_headers(),
        )
        assert resp.status_code == 200


class TestDeleteQueue:
    async def test_delete_queue(self, client: AsyncClient):
        q = await create_queue(client, "delete-me")
        resp = await client.delete(f"/api/v1/queues/{q['id']}", headers=auth_headers())
        assert resp.status_code == 204

        resp2 = await client.get(f"/api/v1/queues/{q['id']}", headers=auth_headers())
        assert resp2.status_code == 404

    async def test_delete_queue_not_found(self, client: AsyncClient):
        resp = await client.delete(f"/api/v1/queues/{uuid.uuid4()}", headers=auth_headers())
        assert resp.status_code == 404


class TestQueueChain:
    async def test_chain_queues(self, client: AsyncClient):
        q1 = await create_queue(client, "first-q")
        q2 = await create_queue(client, "second-q")

        resp = await client.post(
            f"/api/v1/queues/{q2['id']}/chain",
            json={"chain_after_id": q1["id"]},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["chain_after_id"] == q1["id"]

    async def test_chain_nonexistent_target(self, client: AsyncClient):
        q = await create_queue(client, "orphan-q")
        resp = await client.post(
            f"/api/v1/queues/{q['id']}/chain",
            json={"chain_after_id": str(uuid.uuid4())},
            headers=auth_headers(),
        )
        assert resp.status_code == 404

    async def test_unchain_queue(self, client: AsyncClient):
        q1 = await create_queue(client, "chain-a")
        q2 = await create_queue(client, "chain-b")

        await client.post(
            f"/api/v1/queues/{q2['id']}/chain",
            json={"chain_after_id": q1["id"]},
            headers=auth_headers(),
        )
        resp = await client.post(
            f"/api/v1/queues/{q2['id']}/chain",
            json={"chain_after_id": None},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["chain_after_id"] is None


class TestReorderQueueFiles:
    async def test_reorder_files(self, client: AsyncClient):
        from tests.conftest import upload_file

        await create_queue(client, "reorder-q")
        f1 = await upload_file(client, "reorder-q", filename="a.mp3")
        f2 = await upload_file(client, "reorder-q", filename="b.mp3")
        f3 = await upload_file(client, "reorder-q", filename="c.mp3")

        q_resp = await client.get("/api/v1/queues", headers=auth_headers())
        q_id = q_resp.json()["queues"][0]["id"]

        # Reverse order
        resp = await client.post(
            f"/api/v1/queues/{q_id}/reorder",
            json=[f3["file_id"], f2["file_id"], f1["file_id"]],
            headers=auth_headers(),
        )
        assert resp.status_code == 204

        # Verify order
        q_detail = await client.get(f"/api/v1/queues/{q_id}", headers=auth_headers())
        files = q_detail.json()["files"]
        assert files[0]["original_name"] == "c.mp3"
        assert files[1]["original_name"] == "b.mp3"
        assert files[2]["original_name"] == "a.mp3"

    async def test_reorder_wrong_file_id(self, client: AsyncClient):
        q = await create_queue(client, "reorder-bad")
        resp = await client.post(
            f"/api/v1/queues/{q['id']}/reorder",
            json=[str(uuid.uuid4())],
            headers=auth_headers(),
        )
        assert resp.status_code == 422
