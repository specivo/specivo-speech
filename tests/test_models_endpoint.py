from tests.conftest import auth_headers


async def test_models_requires_auth(unauth_client):
    resp = await unauth_client.get("/api/v1/models")
    assert resp.status_code == 401


async def test_models_lists_registry(client):
    resp = await client.get("/api/v1/models", headers=auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    ids = {m["id"] for m in body["models"]}
    assert "whisper-large-v3" in ids
    assert body["default_model"] == "whisper-large-v3"
    assert body["diarization_methods"] == ["pyannote", "none"]
    large = next(m for m in body["models"] if m["id"] == "whisper-large-v3")
    assert large["engine"] == "whisperx"
    assert large["languages"] == ["multi"]
    assert "pyannote" in large["diarization_methods"]


async def test_models_respects_enabled_allowlist(client, db_session):
    from sqlalchemy import text

    await db_session.execute(text("UPDATE settings SET value = 'whisper-large-v3' WHERE key = 'enabled_models'"))
    await db_session.commit()
    resp = await client.get("/api/v1/models", headers=auth_headers())
    ids = [m["id"] for m in resp.json()["models"]]
    assert ids == ["whisper-large-v3"]


async def test_models_report_capabilities(client):
    resp = await client.get("/api/v1/models", headers=auth_headers())
    large = next(m for m in resp.json()["models"] if m["id"] == "whisper-large-v3")
    assert large["capabilities"]["word_timestamps"] is True
    assert large["capabilities"]["cpu_feasible"] is False
