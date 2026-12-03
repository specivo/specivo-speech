"""MACHINE_CONTROL_ENABLED: whether the service may power off its host."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from specivo_speech.api.main import app
from specivo_speech.core.settings import get_settings
from specivo_speech.workers import daemon as worker
from tests.conftest import auth_headers, create_queue, get_test_settings
from tests.test_daemon_worker import _create_queue, conn  # noqa: F401  (fixture)


@pytest.fixture
def machine_control_off():
    app.dependency_overrides[get_settings] = lambda: get_test_settings().model_copy(
        update={"machine_control_enabled": False}
    )
    yield
    app.dependency_overrides[get_settings] = get_test_settings


# --- API ------------------------------------------------------------------------


def test_default_is_on(monkeypatch):
    monkeypatch.delenv("MACHINE_CONTROL_ENABLED", raising=False)
    assert get_test_settings().machine_control_enabled is True


async def test_admin_shutdown_works_when_enabled(client):
    resp = await client.post("/api/v1/admin/shutdown", json={}, headers=auth_headers())
    assert resp.status_code == 200
    assert resp.json()["status"] in ("shutdown_requested", "stopped")


async def test_admin_shutdown_is_404_when_disabled(client, machine_control_off):
    resp = await client.post("/api/v1/admin/shutdown", json={}, headers=auth_headers())
    assert resp.status_code == 404


@pytest.mark.parametrize("action", ["shutdown", "shutdown_delete"])
async def test_shutdown_post_action_refused_when_disabled(client, machine_control_off, action):
    resp = await client.post("/api/v1/queues", json={"name": "q-off", "post_action": action}, headers=auth_headers())
    assert resp.status_code == 422
    assert "machine control" in resp.json()["detail"]


async def test_patch_to_shutdown_refused_but_none_allowed(client, machine_control_off):
    q = await create_queue(client)
    url = f"/api/v1/queues/{q['id']}"
    assert (await client.patch(url, json={"post_action": "shutdown"}, headers=auth_headers())).status_code == 422
    assert (await client.patch(url, json={"post_action": "none"}, headers=auth_headers())).status_code == 200


async def test_shutdown_post_action_allowed_when_enabled(client):
    q = await create_queue(client, post_action="shutdown")
    assert q["post_action"] == "shutdown"


# --- daemon -----------------------------------------------------------------------


def test_daemon_flag(monkeypatch):
    monkeypatch.delenv("MACHINE_CONTROL_ENABLED", raising=False)
    assert worker.machine_control_enabled() is True
    monkeypatch.setenv("MACHINE_CONTROL_ENABLED", "false")
    assert worker.machine_control_enabled() is False


def test_post_action_shuts_down_when_enabled(conn, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MACHINE_CONTROL_ENABLED", "true")
    q = _create_queue(conn, post_action="shutdown")
    with patch.object(worker, "_shutdown_host") as shut:
        assert worker._complete_queue_if_done(conn, q) is True
    shut.assert_called_once_with(60)
    assert worker._get_setting(conn, "daemon_status") == "shutting_down"


def test_post_action_ignored_when_disabled(conn, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MACHINE_CONTROL_ENABLED", "false")
    q = _create_queue(conn, post_action="shutdown_delete")  # already in the database
    with patch.object(worker, "_shutdown_host") as shut:
        assert worker._complete_queue_if_done(conn, q) is False
    shut.assert_not_called()
    assert worker._get_setting(conn, "daemon_status") == "idle"
    with conn.cursor() as cur:
        cur.execute("SELECT event FROM logs WHERE event = 'post_action_ignored'")
        assert cur.fetchone() is not None
    conn.commit()


def test_remote_shutdown_request_ignored_when_disabled(conn, monkeypatch):  # noqa: F811
    import threading

    monkeypatch.setenv("MACHINE_CONTROL_ENABLED", "false")
    worker._update_setting(conn, "daemon_status", "shutdown_requested")
    flag = threading.Event()
    with patch.object(worker, "_shutdown_host") as shut:
        assert worker._handle_remote_shutdown(conn, flag) is False
    shut.assert_not_called()
    assert not flag.is_set()
    assert worker._get_setting(conn, "daemon_status") == "idle"


def test_remote_shutdown_request_honoured_when_enabled(conn, monkeypatch):  # noqa: F811
    import threading

    monkeypatch.setenv("MACHINE_CONTROL_ENABLED", "true")
    worker._update_setting(conn, "daemon_status", "shutdown_requested")
    flag = threading.Event()
    with patch.object(worker, "_shutdown_host") as shut:
        assert worker._handle_remote_shutdown(conn, flag) is True
    shut.assert_called_once()
    assert flag.is_set()
