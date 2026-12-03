from tests.conftest import auth_headers, create_queue, upload_file


async def test_upload_with_model_fields(client):
    await create_queue(client, name="mq")
    f = await upload_file(client, "mq", model="whisper-medium", diarize_method="none")
    file_resp = await client.get(f"/api/v1/files/{f['file_id']}", headers=auth_headers())
    assert file_resp.json()["model"] == "whisper-medium"
    assert file_resp.json()["diarize_method"] == "none"


async def test_upload_rejects_bad_combo(client):
    await create_queue(client, name="mq2")
    resp = await client.post(
        "/api/v1/files/upload",
        data={"queue_name": "mq2", "model": "gigaam-v4-ctc", "language": "th"},
        files={"file": ("t.mp3", b"x", "audio/mpeg")},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


async def test_file_detail_falls_back_to_queue_model(client):
    await create_queue(client, name="mq3", model="whisper-small")
    f = await upload_file(client, "mq3")  # file has no model of its own
    resp = await client.get(f"/api/v1/files/{f['file_id']}", headers=auth_headers())
    assert resp.json()["model"] == "whisper-small"
