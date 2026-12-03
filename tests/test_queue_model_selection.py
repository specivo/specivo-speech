from tests.conftest import auth_headers, create_queue


async def test_create_queue_with_valid_model(client):
    q = await create_queue(client, model="gigaam-v4-ctc", diarize_method="none")
    assert q["model"] == "gigaam-v4-ctc"
    assert q["diarize_method"] == "none"


async def test_create_queue_rejects_bad_language_combo(client):
    resp = await client.post(
        "/api/v1/queues",
        json={"name": "bad", "model": "gigaam-v4-ctc", "language": "th"},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


async def test_create_queue_rejects_bad_diarize_combo(client):
    resp = await client.post(
        "/api/v1/queues",
        json={"name": "bad2", "model": "gigaam-v4-ctc", "diarize_method": "pyannote"},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


async def test_create_queue_rejects_unknown_model(client):
    resp = await client.post(
        "/api/v1/queues",
        json={"name": "bad3", "model": "nope"},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


async def test_patch_queue_validates_model(client):
    q = await create_queue(client)
    resp = await client.patch(
        f"/api/v1/queues/{q['id']}",
        json={"model": "gigaam-v4-ctc", "language": "en"},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


async def test_patch_queue_language_only_validates_against_stored_model(client):
    q = await create_queue(client, model="gigaam-v4-ctc")
    resp = await client.patch(
        f"/api/v1/queues/{q['id']}",
        json={"language": "th"},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


async def test_create_queue_rejects_bad_diarize_method_with_default_model(client):
    resp = await client.post(
        "/api/v1/queues",
        json={"name": "bad4", "diarize_method": "not-a-method"},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


async def test_create_queue_allows_valid_diarize_methods_with_default_model(client):
    q1 = await create_queue(client, diarize_method="pyannote")
    assert q1["diarize_method"] == "pyannote"

    q2 = await create_queue(client, diarize_method="none")
    assert q2["diarize_method"] == "none"
