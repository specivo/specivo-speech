"""API keys in tables, scopes on the routers, and the key command."""

from __future__ import annotations

import os

import psycopg2
import pytest

from specivo_speech.api.main import app
from specivo_speech.core import keys
from specivo_speech.core.settings import Settings, get_settings
from tests.conftest import TEST_PG_DSN, get_test_settings


@pytest.fixture
def pg(db_session):  # db_session truncates the key tables first
    conn = psycopg2.connect(TEST_PG_DSN)
    yield conn
    conn.close()


def _h(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


# --- pure scope rules -------------------------------------------------------


def test_scope_implications():
    assert keys.has_scope(["admin"], "recognize")
    assert keys.has_scope(["batch"], "read")
    assert not keys.has_scope(["read"], "batch")
    assert not keys.has_scope(["recognize"], "read")
    assert not keys.has_scope(["batch"], "recognize")


def test_parse_scopes_rejects_unknown_and_empty():
    assert keys.parse_scopes("read, batch,read") == ["batch", "read"]
    with pytest.raises(ValueError):
        keys.parse_scopes("read,superuser")
    with pytest.raises(ValueError):
        keys.parse_scopes(" , ")


def test_generated_keys_are_unique_and_only_hash_is_stored(pg):
    key = keys.create_client(pg, "c1", ["read"])
    assert key.startswith("ssk_") and keys.KEY_PREFIX == "ssk_" and len(key) > 40
    with pg.cursor() as cur:
        cur.execute("SELECT prefix, key_hash FROM api_keys")
        prefix, key_hash = cur.fetchone()
    assert key_hash == keys.hash_key(key) and key not in (prefix, key_hash)
    assert keys.generate_key() != keys.generate_key()


def test_unknown_scope_is_refused_by_the_database(pg):
    with pytest.raises(psycopg2.IntegrityError):
        keys.create_client(pg, "bad", ["root"])


# --- scopes on the HTTP API -------------------------------------------------


async def test_read_key_can_list_but_not_create(unauth_client, pg):
    key = keys.create_client(pg, "reader", ["read"])
    assert (await unauth_client.get("/api/v1/queues", headers=_h(key))).status_code == 200
    resp = await unauth_client.post("/api/v1/queues", json={"name": "q1"}, headers=_h(key))
    assert resp.status_code == 403
    assert "batch" in resp.json()["detail"]


async def test_batch_key_can_create(unauth_client, pg):
    key = keys.create_client(pg, "uploader", ["batch"])
    resp = await unauth_client.post("/api/v1/queues", json={"name": "q2"}, headers=_h(key))
    assert resp.status_code == 201


async def test_recognize_key_cannot_use_batch_api(unauth_client, pg):
    key = keys.create_client(pg, "phone", ["recognize"])
    assert (await unauth_client.get("/api/v1/queues", headers=_h(key))).status_code == 403
    assert (await unauth_client.get("/api/v1/models", headers=_h(key))).status_code == 403


async def test_settings_need_admin(unauth_client, pg):
    batch = keys.create_client(pg, "b", ["batch"])
    admin = keys.create_client(pg, "a", ["admin"])
    assert (await unauth_client.get("/api/v1/settings", headers=_h(batch))).status_code == 403
    assert (await unauth_client.get("/api/v1/settings", headers=_h(admin))).status_code == 200


async def test_revoked_key_stops_working_and_rotation_keeps_client(unauth_client, pg):
    old = keys.create_client(pg, "rotating", ["read"])
    new = keys.add_key(pg, "rotating")
    assert (await unauth_client.get("/api/v1/queues", headers=_h(old))).status_code == 200
    assert keys.revoke_key(pg, keys.key_prefix(old))
    assert (await unauth_client.get("/api/v1/queues", headers=_h(old))).status_code == 401
    assert (await unauth_client.get("/api/v1/queues", headers=_h(new))).status_code == 200


async def test_disabled_client_is_refused(unauth_client, pg):
    key = keys.create_client(pg, "gone", ["read"])
    assert keys.set_client_active(pg, "gone", False)
    assert (await unauth_client.get("/api/v1/queues", headers=_h(key))).status_code == 401


async def test_unknown_key_is_refused(unauth_client, pg):
    resp = await unauth_client.get("/api/v1/queues", headers=_h(keys.generate_key()))
    assert resp.status_code == 401


async def test_last_used_is_recorded(unauth_client, pg):
    key = keys.create_client(pg, "tracked", ["read"])
    await unauth_client.get("/api/v1/queues", headers=_h(key))
    with pg.cursor() as cur:
        cur.execute("SELECT last_used_at FROM api_keys")
        assert cur.fetchone()[0] is not None


# --- no other kind of key -----------------------------------------------------


@pytest.mark.parametrize("environment", ["production", "development"])
async def test_only_table_keys_are_accepted(unauth_client, monkeypatch, environment):
    # The old shared-key variable and its development default open nothing, in any environment.
    monkeypatch.setenv("API_KEY", "dev-api-key")
    app.dependency_overrides[get_settings] = lambda: get_test_settings().model_copy(update={"environment": environment})
    for token in ("dev-api-key", "test-api-key", keys.KEY_PREFIX):
        resp = await unauth_client.get("/api/v1/queues", headers=_h(token))
        assert resp.status_code == 401, token


async def test_api_key_is_not_a_setting():
    assert "api_key" not in Settings.model_fields


# --- CLI ----------------------------------------------------------------------


def test_cli_create_list_revoke(pg, capsys, monkeypatch):
    port = os.environ.get("POSTGRES_PORT", "5455")
    for k, v in {
        "POSTGRES_HOST": "localhost",
        "POSTGRES_PORT": port,
        "POSTGRES_USER": "transcribe",
        "POSTGRES_PASSWORD": "devpassword",
        "POSTGRES_DB": "transcribe",
    }.items():
        monkeypatch.setenv(k, v)
    assert keys.main(["create", "--name", "cli-client", "--scopes", "recognize"]) == 0
    key = capsys.readouterr().out.strip()
    assert key.startswith(keys.KEY_PREFIX)

    # a second create with the same name is refused with a hint, not a traceback
    assert keys.main(["create", "--name", "cli-client", "--scopes", "recognize"]) == 1
    assert "add-key --name cli-client" in capsys.readouterr().err

    assert keys.main(["list"]) == 0
    listing = capsys.readouterr().out
    assert "cli-client" in listing and keys.key_prefix(key) in listing and key not in listing

    assert keys.main(["revoke", keys.key_prefix(key)]) == 0
    assert keys.main(["revoke", keys.key_prefix(key)]) == 1  # already revoked
    assert keys.main(["create", "--name", "x", "--scopes", "nope"]) == 1
