"""API keys of tenants: scopes on the routers, revocation, expiry, suspension, the commands."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from specivo_speech.api.main import app
from specivo_speech.cli.keys import keys_main, tenants_main
from specivo_speech.core import keys
from specivo_speech.core.settings import Settings, get_settings
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import keys as key_repo
from specivo_speech.store.repos import tenants as tenant_repo
from specivo_speech.store.tables import api_keys
from tests import helpers
from tests.conftest import Tenant, get_test_settings, make_tenant, store_key


def _h(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _new_key(tenant: Tenant, scopes: list[str], name: str = "k", expires_in_secs: float | None = None) -> str:
    with begin() as conn:
        _, key = key_repo.create(conn, tenant.context, name=name, scopes=scopes, expires_in_secs=expires_in_secs)
    return key


# --- pure scope rules -------------------------------------------------------


def test_scope_implications() -> None:
    assert keys.has_scope(["admin"], "recognize")
    assert keys.has_scope(["batch"], "read")
    assert not keys.has_scope(["read"], "batch")
    assert not keys.has_scope(["recognize"], "read")
    assert not keys.has_scope(["batch"], "recognize")


def test_admin_does_not_imply_operator_and_scopes_never_grant_it() -> None:
    assert not keys.has_scope(["admin"], keys.OPERATOR)
    assert keys.has_scope([keys.OPERATOR], keys.OPERATOR)
    assert not keys.has_scope([keys.OPERATOR], "read")
    with pytest.raises(ValueError):
        keys.parse_scopes("admin,operator")


def test_parse_scopes_rejects_unknown_and_empty() -> None:
    assert keys.parse_scopes("read, batch,read") == ["batch", "read"]
    with pytest.raises(ValueError):
        keys.parse_scopes("read,superuser")
    with pytest.raises(ValueError):
        keys.parse_scopes(" , ")


# --- storage ------------------------------------------------------------------


def test_only_the_hash_is_stored(north: Tenant) -> None:
    key = _new_key(north, ["read"])
    assert key.startswith("ssk_") and len(key) > 40
    with guard.unguarded(), begin() as conn:
        prefix, key_hash = conn.execute(select(api_keys.c.prefix, api_keys.c.key_hash)).one()
    assert key_hash == keys.hash_key(key) and key not in (prefix, key_hash)
    assert keys.generate_key() != keys.generate_key()


@pytest.mark.both_dialects
def test_a_prefix_collision_makes_a_new_key(north: Tenant, monkeypatch) -> None:
    taken = _new_key(north, ["read"], name="first")
    fresh = keys.generate_key()
    made = iter([taken[:12] + "x" * (len(taken) - 12), fresh])
    monkeypatch.setattr(keys, "generate_key", lambda: next(made))
    with begin() as conn:
        _, key = key_repo.create(conn, north.context, name="second", scopes=["read"])
    assert key == fresh


def test_key_names_are_unique_within_a_tenant(north: Tenant, south: Tenant) -> None:
    _new_key(north, ["read"], name="uploader")
    _new_key(south, ["read"], name="uploader")
    with pytest.raises(IntegrityError):
        _new_key(north, ["read"], name="uploader")


# --- on the routers -------------------------------------------------------------


async def test_read_key_can_read_but_not_upload(unauth_client, north: Tenant) -> None:
    key = _new_key(north, ["read"])
    assert (await unauth_client.get("/v1/models", headers=_h(key))).status_code == 200
    resp = await unauth_client.post("/v1/files", files={"file": ("a.mp3", b"x", "audio/mpeg")}, headers=_h(key))
    assert resp.status_code == 403


async def test_recognize_key_cannot_use_the_batch_api(unauth_client, north: Tenant) -> None:
    key = _new_key(north, ["recognize"])
    assert (await unauth_client.get("/v1/models", headers=_h(key))).status_code == 403


async def test_admin_status_needs_the_operator_scope(unauth_client, north: Tenant) -> None:
    for name, scopes in (("batch", ["batch"]), ("admin", ["admin"])):
        key = _new_key(north, scopes, name)
        assert (await unauth_client.get("/v1/admin/status", headers=_h(key))).status_code == 403
    operator = _new_key(north, [keys.OPERATOR], "operator")
    assert (await unauth_client.get("/v1/admin/status", headers=_h(operator))).status_code == 200


async def test_revoked_key_stops_working_and_another_key_keeps_the_tenant(unauth_client, north: Tenant) -> None:
    old, new = _new_key(north, ["read"], "old"), _new_key(north, ["read"], "new")
    with begin() as conn:
        assert key_repo.revoke_by_prefix(conn, keys.key_prefix(old))
    assert (await unauth_client.get("/v1/models", headers=_h(old))).status_code == 401
    assert (await unauth_client.get("/v1/models", headers=_h(new))).status_code == 200


async def test_expired_key_is_refused(unauth_client, north: Tenant) -> None:
    key = _new_key(north, ["read"], expires_in_secs=-1)
    assert (await unauth_client.get("/v1/models", headers=_h(key))).status_code == 401


async def test_a_suspended_tenants_keys_are_refused(unauth_client, north: Tenant) -> None:
    key = _new_key(north, ["read"])
    with begin() as conn:
        tenant_repo.set_status(conn, north.id, "suspended")
    assert (await unauth_client.get("/v1/models", headers=_h(key))).status_code == 401
    with begin() as conn:
        tenant_repo.set_status(conn, north.id, "active")
    assert (await unauth_client.get("/v1/models", headers=_h(key))).status_code == 200


async def test_unknown_key_is_refused(unauth_client) -> None:
    assert (await unauth_client.get("/v1/models", headers=_h(keys.generate_key()))).status_code == 401


async def test_last_used_is_recorded(unauth_client, north: Tenant) -> None:
    key = _new_key(north, ["read"])
    await unauth_client.get("/v1/models", headers=_h(key))
    with guard.unguarded(), begin() as conn:
        assert conn.execute(select(api_keys.c.last_used_at)).scalar_one() is not None


@pytest.mark.parametrize("environment", ["production", "development"])
async def test_only_stored_keys_are_accepted(unauth_client, monkeypatch, environment: str) -> None:
    # The old shared-key variable and its development default open nothing, in any environment.
    monkeypatch.setenv("API_KEY", "dev-api-key")
    app.dependency_overrides[get_settings] = lambda: get_test_settings().model_copy(update={"environment": environment})
    for token in ("dev-api-key", "test-api-key", keys.KEY_PREFIX):
        assert (await unauth_client.get("/v1/models", headers=_h(token))).status_code == 401, token


def test_api_key_is_not_a_setting() -> None:
    assert "api_key" not in Settings.model_fields


# --- commands -------------------------------------------------------------------


def test_tenant_commands(db, capsys) -> None:
    assert tenants_main(["create", "lakeside", "--default-language", "th"]) == 0
    capsys.readouterr()
    assert tenants_main(["create", "lakeside"]) == 1
    assert tenants_main(["list"]) == 0
    assert "lakeside" in capsys.readouterr().out
    assert tenants_main(["suspend", "lakeside"]) == 0
    assert tenants_main(["activate", "lakeside"]) == 0
    assert tenants_main(["suspend", "nobody"]) == 1


def test_tenant_quota_command(db, capsys) -> None:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import tenants

    lakeside = make_tenant("lakeside")
    assert tenants_main(["set", "lakeside", "--max-priority", "7"]) == 0
    with begin() as conn:
        assert tenants.get(conn, lakeside.id).quotas == {"max_priority": 7}  # ty: ignore[missing-union-attribute]
    assert tenants_main(["list"]) == 0
    assert "max_priority=7" in capsys.readouterr().out
    assert tenants_main(["set", "lakeside", "--max-priority", "default"]) == 0
    with begin() as conn:
        assert tenants.get(conn, lakeside.id).quotas == {}  # ty: ignore[missing-union-attribute]
    assert tenants_main(["set", "lakeside", "--max-priority", "10"]) == 1
    assert tenants_main(["set", "nobody", "--max-priority", "3"]) == 1


def test_tenant_quotas_by_name(db, capsys) -> None:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import tenants

    lakeside = make_tenant("lakeside")
    argv = ["set", "lakeside", "--quota", "max_queued_jobs=20", "--quota", "audio_hours_per_day=1.5"]
    assert tenants_main(argv) == 0
    with begin() as conn:
        held = tenants.get(conn, lakeside.id).quotas  # ty: ignore[missing-union-attribute]
    assert held == {"max_queued_jobs": 20, "audio_hours_per_day": 1.5}
    capsys.readouterr()
    assert tenants_main(["quotas", "lakeside"]) == 0
    out = capsys.readouterr().out
    assert "max_queued_jobs" in out and "20" in out and "storage_gb" in out and "default" in out
    assert tenants_main(["set", "lakeside", "--quota", "max_queued_jobs=default"]) == 0
    with begin() as conn:
        assert tenants.get(conn, lakeside.id).quotas == {"audio_hours_per_day": 1.5}  # ty: ignore[missing-union-attribute]
    for bad in ("max_queued_jobs=1.5", "no_such=1", "max_queued_jobs", "storage_gb=-1"):
        assert tenants_main(["set", "lakeside", "--quota", bad]) == 1
    assert tenants_main(["set", "lakeside"]) == 1  # nothing to set


def test_tenant_usage_command(db, capsys) -> None:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import usage

    lakeside = make_tenant("lakeside")
    with begin(lakeside.context) as conn:
        usage.add(conn, lakeside.context, usage.Usage(kind="transcription", audio_ms=90_000, compute_ms=9_000))
    capsys.readouterr()
    assert tenants_main(["usage", "lakeside", "--group-by", "day,kind"]) == 0
    out = capsys.readouterr().out
    assert "transcription" in out and "90.0" in out
    assert tenants_main(["usage", "lakeside", "--group-by", "week"]) == 1
    assert tenants_main(["usage", "lakeside", "--from", "yesterday"]) == 1
    assert tenants_main(["usage", "nobody"]) == 1


def test_key_rate_limit_commands(db, capsys) -> None:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import keys as key_repo

    lakeside = make_tenant("lakeside")
    args = ["create", "--tenant", "lakeside", "--name", "uploader", "--scopes", "batch"]
    assert keys_main([*args, "--requests-per-minute", "120"]) == 0
    key = capsys.readouterr().out.strip()
    prefix = keys.key_prefix(key)
    with begin() as conn:
        (row,) = key_repo.list_for_tenant(conn, lakeside.context)
    assert row.rate_limits == {"requests_per_minute": 120}
    assert keys_main(["limit", prefix, "--requests-per-minute", "none"]) == 0
    with begin() as conn:
        (row,) = key_repo.list_for_tenant(conn, lakeside.context)
    assert not row.rate_limits
    assert keys_main(["limit", prefix, "--requests-per-minute", "lots"]) == 1
    assert keys_main(["limit", "ssk_nothing0", "--requests-per-minute", "5"]) == 1


def test_key_commands_create_list_revoke(db, capsys) -> None:
    make_tenant("lakeside")
    assert keys_main(["create", "--tenant", "lakeside", "--name", "uploader", "--scopes", "batch"]) == 0
    key = capsys.readouterr().out.strip()
    assert key.startswith(keys.KEY_PREFIX)

    # the same name again is refused with a message, not a traceback
    assert keys_main(["create", "--tenant", "lakeside", "--name", "uploader", "--scopes", "batch"]) == 1
    assert "uploader" in capsys.readouterr().err

    assert keys_main(["list"]) == 0
    listing = capsys.readouterr().out
    assert "lakeside" in listing and keys.key_prefix(key) in listing and key not in listing

    assert keys_main(["revoke", keys.key_prefix(key)]) == 0
    assert keys_main(["revoke", keys.key_prefix(key)]) == 1  # already revoked
    assert keys_main(["create", "--tenant", "lakeside", "--name", "x", "--scopes", "nope"]) == 1


def test_key_expiry_and_its_listing_go_by_the_database_clock(db, capsys, monkeypatch) -> None:
    """The command's own clock two days ahead changes neither the expiry it sets nor the
    state it lists."""
    from specivo_speech.cli import keys as cli_keys

    helpers.skew_app_clock(monkeypatch, cli_keys, timedelta(days=2))
    lakeside = make_tenant("lakeside")
    assert (
        keys_main(["create", "--tenant", "lakeside", "--name", "day", "--scopes", "read", "--expires-in-days", "1"])
        == 0
    )
    capsys.readouterr()
    with guard.unguarded(), begin() as conn:
        expires_at = conn.execute(select(api_keys.c.expires_at).where(api_keys.c.name == "day")).scalar_one()
    assert abs(expires_at - (helpers.db_now() + timedelta(days=1))) < timedelta(minutes=1)
    _new_key(lakeside, ["read"], "gone", expires_in_secs=-1)
    assert keys_main(["list", "--tenant", "lakeside"]) == 0
    states = {line.split()[1]: line.split()[4] for line in capsys.readouterr().out.splitlines()}
    assert states == {"day": "active", "gone": "expired"}


def test_operator_keys_only_through_the_operator_flag(db, capsys) -> None:
    make_tenant("ops")
    assert keys_main(["create", "--tenant", "ops", "--name", "a", "--scopes", "operator"]) == 1
    assert keys_main(["create", "--tenant", "ops", "--name", "a"]) == 1  # neither --scopes nor --operator
    capsys.readouterr()
    assert keys_main(["create", "--tenant", "ops", "--name", "status", "--operator"]) == 0
    key = capsys.readouterr().out.strip()
    with begin() as conn:
        row = key_repo.find_by_hash(conn, keys.hash_key(key))
    assert row is not None and row.scopes == [keys.OPERATOR]
    assert keys_main(["create", "--tenant", "ops", "--name", "both", "--scopes", "admin", "--operator"]) == 0
    key = capsys.readouterr().out.strip()
    with begin() as conn:
        row = key_repo.find_by_hash(conn, keys.hash_key(key))
    assert row is not None and row.scopes == ["admin", keys.OPERATOR]


def test_revoke_with_a_tenant_refuses_another_tenants_key(db, capsys) -> None:
    lakeside, hillside = make_tenant("lakeside"), make_tenant("hillside")
    key = _new_key(lakeside, ["read"])
    prefix = keys.key_prefix(key)
    assert keys_main(["revoke", prefix, "--tenant", hillside.name]) == 1
    assert "belongs to tenant 'lakeside'" in capsys.readouterr().err
    with begin() as conn:
        assert key_repo.find_by_hash(conn, keys.hash_key(key)) is not None  # still active
    assert keys_main(["revoke", prefix, "--tenant", lakeside.name]) == 0
    with begin() as conn:
        assert key_repo.find_by_hash(conn, keys.hash_key(key)) is None


def test_key_command_needs_an_existing_tenant_unless_asked(db, capsys) -> None:
    assert keys_main(["create", "--tenant", "hillside", "--name", "a", "--scopes", "read"]) == 1
    assert "tenants create hillside" in capsys.readouterr().err
    assert keys_main(["create", "--tenant", "hillside", "--create-tenant", "--name", "a", "--scopes", "read"]) == 0


def test_store_key_helper_stores_the_given_key(north: Tenant) -> None:
    store_key(north, "ssk_given-key-for-the-helper-test-000001", ["read"], name="given")
    with begin() as conn:
        row = key_repo.find_by_hash(conn, keys.hash_key("ssk_given-key-for-the-helper-test-000001"))
    assert row is not None and row.tenant_id == north.id
