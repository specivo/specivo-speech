"""Tests for the settings API."""

import pytest

from tests.conftest import auth_headers


@pytest.mark.asyncio
async def test_list_settings(client):
    resp = await client.get("/api/v1/settings", headers=auth_headers())
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    keys = {s["key"] for s in data}
    assert "whisper_model" in keys
    assert "device" in keys
    assert "daemon_status" in keys


@pytest.mark.asyncio
async def test_update_setting(client):
    resp = await client.put(
        "/api/v1/settings/whisper_model",
        json={"value": "medium"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    assert resp.json()["value"] == "medium"

    # Verify it persisted
    resp = await client.get("/api/v1/settings", headers=auth_headers())
    settings = {s["key"]: s["value"] for s in resp.json()}
    assert settings["whisper_model"] == "medium"


@pytest.mark.asyncio
async def test_reject_read_only_setting(client):
    resp = await client.put(
        "/api/v1/settings/daemon_status",
        json={"value": "running"},
        headers=auth_headers(),
    )
    assert resp.status_code == 403
    assert "read-only" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_update_nonexistent_setting(client):
    resp = await client.put(
        "/api/v1/settings/nonexistent_key",
        json={"value": "foo"},
        headers=auth_headers(),
    )
    assert resp.status_code == 404
