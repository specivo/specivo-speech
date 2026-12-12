"""The audit log: who changed what, written with the change, readable by the operator only,
holding ids and counts, never content; expired only through the owner's function."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import Engine, insert, select, text, update
from sqlalchemy.exc import IntegrityError

from specivo_speech.api import throttle_audit
from specivo_speech.core import keys as keygen
from specivo_speech.store import guard, migrate
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import audit, clock
from specivo_speech.store.tables import audit_log, audit_settings
from tests import helpers, v1
from tests.conftest import Tenant, auth_headers, operator_headers
from tests.databases import ON_SQLITE
from tests.webhooks_kit import local_settings, register

# Also run on SQLite (SPEECH_TEST_DB=sqlite) and through PgBouncer (make test-pgbouncer).
pytestmark = [pytest.mark.both_dialects, pytest.mark.pgbouncer]

URL = "/v1/admin/audit-log"
RECEIVER = "http://127.0.0.1:9/hooks"


def audit_rows(action: str | None = None) -> list[audit.AuditRow]:
    """Every audit row (oldest first), or those of ``action``."""
    with guard.unguarded(), begin() as conn:
        rows = audit.page(conn, audit.AuditFilter(action=action), 10_000)
    return list(reversed(rows))


def _actions() -> list[str]:
    return [r.action for r in audit_rows()]


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


# -- entries --------------------------------------------------------------------------------------


def test_every_action_has_an_allow_list_and_the_schema_lists_it() -> None:
    from specivo_speech.api.v1.schemas.admin import AUDIT_ACTIONS

    assert set(audit.DETAIL_KEYS) == set(audit.Action)
    assert set(AUDIT_ACTIONS) == {str(a) for a in audit.Action}


@pytest.mark.parametrize(
    "details",
    [
        {"prefix": "a name with spaces"},
        {"prefix": "x" * 65},
        {"prefix": "file.wav name"},
        {"scopes": [{"nested": 1}]},
        {"unknown": 1},
    ],
)
def test_details_hold_only_listed_keys_and_id_like_values(details: dict[str, Any]) -> None:
    with pytest.raises(audit.InvalidAuditEntry):
        audit.AuditEntry(audit.Action.KEY_CREATED, "cli", details=details).values()


def test_an_address_that_is_not_one_is_left_out_and_targets_are_ids() -> None:
    entry = audit.AuditEntry(audit.Action.KEY_REVOKED, "key", ip="testclient", details={"prefix": "ssk_abc"})
    assert entry.values()["ip"] is None
    assert audit.AuditEntry(audit.Action.KEY_REVOKED, "key", ip="2001:db8::1").values()["ip"] == "2001:db8::1"
    with pytest.raises(audit.InvalidAuditEntry):
        audit.AuditEntry(audit.Action.FILE_DELETED, "key", target_kind="file", target_id="my file.wav").values()
    with pytest.raises(audit.InvalidAuditEntry):
        audit.AuditEntry(audit.Action.FILE_DELETED, "someone").values()


def test_the_database_sets_id_time_and_role(db: Engine) -> None:
    with begin() as conn:
        audit.record(conn, audit.AuditEntry(audit.Action.SCHEMA_MIGRATED, "cli", details={"to_revision": "x"}))
    [row] = audit_rows()
    with guard.unguarded(), begin() as conn:
        user = "local" if ON_SQLITE else conn.execute(text("SELECT current_user")).scalar_one()
        assert row.db_role == user and row.id >= 1
        assert abs((clock.now(conn) - row.at).total_seconds()) < 60
        if not ON_SQLITE:  # the form of an action is a regular expression
            with pytest.raises(IntegrityError):
                conn.execute(insert(audit_log).values(actor_kind="cli", action="Not An Action"))


# -- the CLI --------------------------------------------------------------------------------------


def test_operator_commands_are_audited(db: Engine, capsys) -> None:
    from specivo_speech.cli.keys import keys_main, tenants_main

    assert tenants_main(["create", "lake", "--default-language", "th"]) == 0
    assert keys_main(["create", "--tenant", "lake", "--name", "ci", "--scopes", "read"]) == 0
    key = capsys.readouterr().out.strip().splitlines()[-1]
    prefix = keygen.key_prefix(key)
    assert keys_main(["limit", prefix, "--requests-per-minute", "60"]) == 0
    assert tenants_main(["suspend", "lake"]) == 0
    assert tenants_main(["activate", "lake"]) == 0
    assert tenants_main(["set", "lake", "--max-priority", "7", "--transcript-days", "30"]) == 0
    assert keys_main(["revoke", prefix]) == 0
    assert tenants_main(["purge", "lake", "--yes"]) == 0
    assert _actions() == [
        "tenant.created",
        "key.created",
        "key.limit_changed",
        "tenant.suspended",
        "tenant.activated",
        "tenant.settings_changed",
        "key.revoked",
        "tenant.purge_requested",
    ]
    rows = audit_rows()
    assert {r.actor_kind for r in rows} == {"cli"} and len({r.tenant_id for r in rows}) == 1
    created = rows[1]
    assert created.details == {"prefix": prefix, "scopes": ["read"], "operator": False}
    assert set(rows[5].details) == {"quotas", "retention"} and rows[5].details["quotas"] == {"max_priority": 7}
    of_the_key = [r for r in rows if r.action.startswith("key.")]
    assert {r.target_kind for r in of_the_key} == {"key"} and len({r.target_id for r in of_the_key}) == 1
    assert all(r.details["prefix"] == prefix for r in of_the_key)
    stored = repr([(r.details, r.target_id) for r in rows])
    assert "lake" not in stored and "ci" not in stored.replace("cli", "") and key not in stored


def test_a_tenant_created_with_its_first_key_is_audited(db: Engine) -> None:
    from specivo_speech.cli.keys import keys_main

    assert keys_main(["create", "--tenant", "pond", "--create-tenant", "--name", "ci", "--scopes", "read"]) == 0
    assert _actions() == ["tenant.created", "key.created"]


@pytest.mark.parametrize("value", ["2026-12-01T00:00:00", "yesterday"])
def test_the_audit_command_wants_a_time_with_its_offset(value: str, capsys) -> None:
    from specivo_speech.cli.audit import main

    with pytest.raises(SystemExit) as stop:
        main(["list", "--since", value])
    assert stop.value.code == 2
    assert "--since" in capsys.readouterr().err


def test_the_audit_command_lists_rows_and_sets_the_retention(db: Engine, capsys) -> None:
    from specivo_speech.cli.audit import main

    with begin() as conn:
        audit.record(conn, audit.AuditEntry(audit.Action.SCHEMA_MIGRATED, "cli", details={"to_revision": "r7"}))
    assert main(["list", "--json"]) == 0
    assert '"action": "schema.migrated"' in capsys.readouterr().out
    assert main(["retention"]) == 0
    assert "365 days" in capsys.readouterr().out
    assert main(["retention", "10"]) == 2
    assert main(["retention", "730"]) == 0
    assert main(["list", "--action", "audit_log.retention_changed"]) == 0
    out = capsys.readouterr().out
    assert "730 days" in out and "audit_log.retention_changed" in out
    with guard.unguarded(), begin() as conn:
        assert audit.retention_days(conn) == 730
        conn.execute(update(audit_settings).values(retention_days=365))


def test_the_audit_command_lists_one_tenants_rows(db: Engine, north: Tenant, south: Tenant, capsys) -> None:
    from specivo_speech.cli.audit import main

    with begin() as conn:
        for tenant, target in ((north, "north-key"), (south, "south-key")):
            audit.record(
                conn, audit.AuditEntry(audit.Action.KEY_CREATED, "system", tenant_id=tenant.id, target_id=target)
            )
        audit.record(conn, audit.AuditEntry(audit.Action.RETENTION_RUN, "system"))
    for given in (north.name, str(north.id)):
        assert main(["list", "--json", "--tenant", given]) == 0
        out = capsys.readouterr().out
        assert "north-key" in out and len(out.splitlines()) == 1
    assert main(["list", "--tenant", "nobody"]) == 1
    assert "no tenant named 'nobody'" in capsys.readouterr().err


def test_the_audit_command_takes_a_tenants_id_before_a_name(db: Engine, north: Tenant, capsys) -> None:
    """A tenant may be named like another one's id: the id still means that other tenant."""
    from specivo_speech.cli.audit import main
    from tests.conftest import make_tenant

    namesake = make_tenant(str(north.id))
    unknown = str(uuid.uuid4())
    by_name = make_tenant(unknown)  # looks like an id, and no tenant has that id
    with begin() as conn:
        for tenant, target in ((north, "north-key"), (namesake, "namesake-key"), (by_name, "by-name-key")):
            entry = audit.AuditEntry(audit.Action.KEY_CREATED, "system", tenant_id=tenant.id, target_id=target)
            audit.record(conn, entry)
    for given, target in ((str(north.id), "north-key"), (str(namesake.id), "namesake-key"), (unknown, "by-name-key")):
        assert main(["list", "--json", "--tenant", given]) == 0
        out = capsys.readouterr().out
        assert target in out and len(out.splitlines()) == 1


@pytest.mark.pg_only  # revisions before the first SQLite schema
def test_a_migration_to_the_head_is_audited(store_engines: Engine, monkeypatch, capsys) -> None:
    from specivo_speech.cli.migrate import main

    monkeypatch.setattr(migrate, "_engine", lambda engine, migration=True: (store_engines, False))
    try:
        assert main(["--to", "0007_audit_log"]) == 0
        with begin() as conn:
            conn.execute(text("DELETE FROM audit_log"))
        migrate.downgrade(store_engines, "0006_job_trace")
        assert main([]) == 0
        [row] = audit_rows("schema.migrated")
        assert row.details == {"from_revision": "0006_job_trace", "to_revision": migrate.head_revision()}
    finally:
        migrate.run_migrations(store_engines)


# -- the API --------------------------------------------------------------------------------------


async def test_webhook_endpoint_changes_are_audited_with_the_request(client: AsyncClient, north: Tenant) -> None:
    created = await register(client, RECEIVER, events=["job.succeeded"])
    endpoint = created["id"]
    resp = await client.patch(
        f"/v1/webhook-endpoints/{endpoint}",
        json={"enabled": False, "description": "a private note"},
        headers={**auth_headers(), "X-Request-Id": "req-123"},
    )
    assert resp.status_code == 200
    assert (await client.post(f"/v1/webhook-endpoints/{endpoint}/rotate-secret", headers=auth_headers())).is_success
    assert (await client.delete(f"/v1/webhook-endpoints/{endpoint}", headers=auth_headers())).status_code == 204
    rows = audit_rows()
    assert [r.action for r in rows] == [
        "webhook_endpoint.created",
        "webhook_endpoint.updated",
        "webhook_endpoint.secret_rotated",
        "webhook_endpoint.deleted",
    ]
    assert {(r.tenant_id, r.target_kind, r.target_id, r.actor_kind) for r in rows} == {
        (north.id, "webhook_endpoint", endpoint, "key")
    }
    assert rows[0].details == {"events": ["job.succeeded"], "enabled": True, "default": False}
    assert rows[1].details == {"fields": ["description", "disabled_reason", "enabled"], "enabled": False}
    assert rows[1].request_id == "req-123" and rows[1].ip == "127.0.0.1" and rows[1].actor_key_id is not None
    stored = repr([r.details for r in rows])
    assert "private note" not in stored and "127.0.0.1:9" not in stored and created["secret"] not in stored


async def test_deletions_through_the_api_are_audited(client: AsyncClient, north: Tenant) -> None:
    file_id = (await v1.upload(client, part_name="secret-name.mp3"))["id"]
    resp = await client.delete(f"/v1/files/{file_id}", headers=auth_headers())
    assert resp.status_code == 204
    [row] = audit_rows("file.deleted")
    assert (row.target_kind, row.target_id, row.tenant_id) == ("file", file_id, north.id)
    assert row.details == {"receipt_id": resp.headers["Deletion-Receipt"], "files": 1}
    assert "secret-name" not in repr(row)
    # deleted already: nothing to delete, no second row
    assert (await client.delete(f"/v1/files/{file_id}", headers=auth_headers())).status_code in (204, 404)
    assert len(audit_rows("file.deleted")) == 1


async def test_only_the_operator_reads_the_log_and_every_read_is_recorded(client: AsyncClient, north: Tenant) -> None:
    await register(client, RECEIVER)
    assert v1.error(await client.get(URL, headers=auth_headers()), 403)["code"] == "insufficient_scope"
    resp = await client.get(URL, params={"tenant_id": str(north.id), "limit": 1}, headers=operator_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [e["action"] for e in body["data"]] == ["webhook_endpoint.created"]
    assert body["next_cursor"] is None
    [read] = audit_rows("audit_log.read")
    assert read.details == {"tenant_id": str(north.id), "limit": 1, "rows": 1} and read.tenant_id is None
    newest = (await client.get(URL, params={"limit": 1}, headers=operator_headers())).json()
    assert newest["data"][0]["action"] == "audit_log.read" and newest["next_cursor"]
    older = await client.get(URL, params={"limit": 1, "cursor": newest["next_cursor"]}, headers=operator_headers())
    assert older.json()["data"][0]["id"] < newest["data"][0]["id"]
    assert v1.error(await client.get(URL, params={"action": "DROP TABLE"}, headers=operator_headers()), 422)


async def test_a_naive_time_filter_is_refused(client: AsyncClient) -> None:
    for name in ("since", "until"):
        resp = await client.get(URL, params={name: "2026-12-01T00:00:00"}, headers=operator_headers())
        assert v1.error(resp, 422), resp.text
    aware = await client.get(URL, params={"since": "2026-12-01T00:00:00+07:00"}, headers=operator_headers())
    assert aware.status_code == 200, aware.text


async def test_an_audit_row_rolls_back_with_its_action(client: AsyncClient, monkeypatch) -> None:
    """The row is written in the action's transaction: a failure after it leaves neither."""
    import types

    from specivo_speech.api.v1.services import audit_trail
    from specivo_speech.api.v1.services import webhooks as service

    def record_then_fail(*args: Any, **kwargs: Any) -> None:
        audit_trail.record(*args, **kwargs)
        raise RuntimeError("after the audit row")

    monkeypatch.setattr(service, "audit_trail", types.SimpleNamespace(record=record_then_fail))
    try:
        resp = await client.post(
            "/v1/webhook-endpoints", json={"url": RECEIVER, "events": ["job.succeeded"]}, headers=auth_headers()
        )
    except RuntimeError:
        pass
    else:
        assert resp.status_code == 500
    assert audit_rows() == []
    with guard.unguarded(), begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM webhook_endpoints")).scalar_one() == 0


async def test_throttled_key_lookups_are_audited_within_bounds(client: AsyncClient, test_settings, monkeypatch) -> None:
    monkeypatch.setattr(test_settings, "auth_failures_per_minute", 6)
    monkeypatch.setattr(test_settings, "auth_failure_burst", 1)
    bad = {"Authorization": "Bearer ssk_not_a_key_at_all_000000000000000000"}
    statuses = [(await client.get("/v1/models", headers=bad)).status_code for _ in range(5)]
    assert statuses == [401, 429, 429, 429, 429]
    [row] = audit_rows("auth.throttled")
    assert (row.actor_kind, row.ip, row.details) == ("system", "127.0.0.1", {"wait_secs": 10})
    assert "ssk_not" not in repr(row)


def test_the_throttle_audit_caps_rows_per_address_and_per_minute() -> None:
    now = [0.0]
    gate = throttle_audit.ThrottleAudit(clock=lambda: now[0])
    assert gate.admit("192.0.2.1") == (True, 0)
    assert gate.admit("192.0.2.1") == (False, 0)
    assert gate.admit("2001:db8::1") == (True, 0)
    assert gate.admit("2001:db8::2") == (False, 0)  # the same /64
    written = sum(gate.admit(f"198.51.100.{i}")[0] for i in range(100))
    assert written == throttle_audit.MAX_ROWS_PER_MINUTE - 2
    now[0] = 61.0
    assert gate.admit("192.0.2.1") == (True, 100 - written)
    assert gate.admit("192.0.2.9") == (True, 0)


# -- the housekeeper ------------------------------------------------------------------------------


def _old_row(days: int) -> None:
    with guard.unguarded(), begin() as conn:
        at = clock.now(conn) - timedelta(days=days)
        conn.execute(insert(audit_log).values(at=at, actor_kind="cli", action="schema.migrated"))


def test_expiry_keeps_the_retention_never_less_than_30_days_and_audits_itself(db: Engine) -> None:
    for days in (400, 380, 200, 20):
        _old_row(days)
    with begin() as conn:
        assert audit.expire(conn, 1) == 1
        assert audit.expire(conn, 100) == 1
        assert audit.expire(conn, 100) == 0
    assert len(audit_rows("schema.migrated")) == 2
    assert [r.details for r in audit_rows("audit_log.expired")] == [
        {"rows": 1, "retention_days": 365},
        {"rows": 1, "retention_days": 365},
    ]
    with guard.unguarded(), begin() as conn:
        conn.execute(update(audit_settings).values(retention_days=0))
        assert audit.expire(conn, 100) == 0
        conn.execute(update(audit_settings).values(retention_days=365))
        with pytest.raises(IntegrityError):
            conn.execute(update(audit_settings).values(retention_days=5))


def test_the_retention_sweep_expires_audit_rows_and_records_its_run(db: Engine, tmp_path) -> None:
    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.core.settings import RetentionSettings
    from specivo_speech.housekeeper.retention import RetentionSweeper

    sweeper = RetentionSweeper(LocalBlobStore(tmp_path), RetentionSettings().retention_limits())
    report = sweeper.run_once()
    assert report.audit_rows == 0 and audit_rows() == []  # nothing done: no row
    _old_row(500)
    report = sweeper.run_once()
    assert report.audit_rows == 1
    assert _actions() == ["audit_log.expired"]  # the sweep itself deleted nothing else


def test_a_purge_is_audited_without_the_tenant_name(db: Engine, tmp_path) -> None:
    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.housekeeper import purge
    from specivo_speech.store.repos import tenants
    from tests.conftest import make_tenant

    tenant = make_tenant("orchard")
    with begin() as conn:
        tenants.mark_deleting(conn, tenant.id)
    [result] = purge.purge_pending(LocalBlobStore(tmp_path))
    assert result.done
    [row] = audit_rows("tenant.purged")
    assert (row.tenant_id, row.target_id, row.actor_kind) == (tenant.id, str(tenant.id), "system")
    assert set(row.details) == {"receipt_id", "counts", "blobs"} and "orchard" not in repr(row)


def _row_with_address(tenant: Tenant) -> None:
    with begin() as conn:
        audit.record(conn, audit.AuditEntry(audit.Action.KEY_CREATED, "key", tenant_id=tenant.id, ip="192.0.2.7"))


def test_a_purge_clears_the_tenants_client_addresses(db: Engine, north: Tenant, south: Tenant, tmp_path) -> None:
    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.housekeeper import purge
    from specivo_speech.store.repos import tenants

    _row_with_address(north)
    _row_with_address(south)
    with begin() as conn:
        assert audit.clear_addresses(conn, north.context) == 0  # only of a tenant being purged
        tenants.mark_deleting(conn, north.id)
    purge.purge_pending(LocalBlobStore(tmp_path))
    assert [(r.tenant_id, r.ip) for r in audit_rows("key.created")] == [(north.id, None), (south.id, "192.0.2.7")]
    [row] = audit_rows("audit_log.addresses_cleared")
    assert (row.tenant_id, row.actor_kind, row.target_kind, row.target_id, row.details) == (
        *(north.id, "system", "tenant", str(north.id)),
        {"rows": 1},
    )
    _row_with_address(north)  # requests that were under way when the purge ran
    _row_with_address(north)
    with begin() as conn:
        assert audit.clear_addresses(conn, north.context) == 2
        assert audit.clear_addresses(conn, north.context) == 0  # nothing left: no row either
    assert [r.details["rows"] for r in audit_rows("audit_log.addresses_cleared")] == [1, 2]


def test_one_tenant_cannot_flood_the_log_with_killed_tools(db: Engine, north: Tenant, south: Tenant) -> None:
    job, other = helpers.running_conversion(north), helpers.running_conversion(south)
    with begin(north.context) as conn:
        assert not audit.record_tool_killed(conn, north.context, other, "cpu")  # another tenant's job
        written = [audit.record_tool_killed(conn, north.context, job, "cpu") for _ in range(12)]
    assert written == [True] * audit.TOOL_KILLED_PER_HOUR + [False] * 2
    with begin(south.context) as conn:
        assert audit.record_tool_killed(conn, south.context, other, "output")
    rows = audit_rows("media.tool_killed")
    assert len(rows) == audit.TOOL_KILLED_PER_HOUR + 1
    assert (rows[0].actor_kind, rows[0].target_id, rows[0].details) == ("system", str(job), {"limit": "cpu"})


# -- the migration --------------------------------------------------------------------------------


@pytest.mark.pg_only
def test_the_audit_revision_upgrades_and_downgrades(store_engines: Engine) -> None:
    try:
        migrate.downgrade(store_engines, "0006_job_trace")
        with guard.unguarded(), store_engines.connect() as conn:
            assert conn.execute(text("SELECT to_regclass('audit_log')")).scalar_one() is None
            assert conn.execute(text("SELECT to_regprocedure('audit_log_expire(integer)')")).scalar_one() is None
        migrate.run_migrations(store_engines, "0007_audit_log")
        with guard.unguarded(), store_engines.connect() as conn:
            assert conn.execute(select(audit_settings.c.retention_days)).scalar_one() == 365
            public = conn.execute(
                text("SELECT has_function_privilege('public', 'audit_log_expire(integer)', 'EXECUTE')")
            ).scalar_one()
            assert public is False
            definer = conn.execute(
                text("SELECT prosecdef, proconfig FROM pg_proc WHERE proname = 'audit_log_expire'")
            ).one()
            assert definer[0] is True and "search_path=pg_catalog, pg_temp" in definer[1]
    finally:
        migrate.run_migrations(store_engines)


def test_a_retention_day_value_outside_the_bounds_is_refused(db: Engine) -> None:
    with begin() as conn:
        with pytest.raises(ValueError):
            audit.set_retention(conn, 29)
        audit.set_retention(conn, 0)
        assert audit.retention_days(conn) == 0
        audit.set_retention(conn, 365)


def test_rows_are_listed_newest_first_with_filters(db: Engine) -> None:
    tenant = uuid.uuid4()
    with begin() as conn:
        for action in ("tenant.created", "key.created", "key.revoked"):
            audit.record(conn, audit.AuditEntry(audit.Action(action), "cli", tenant_id=tenant))
        audit.record(conn, audit.AuditEntry(audit.Action.SCHEMA_MIGRATED, "cli"))
        everyone = audit.page(conn, audit.AuditFilter(), 10)
        assert [r.action for r in everyone][0] == "schema.migrated"
        mine = audit.page(conn, audit.AuditFilter(tenant_id=tenant), 10)
        assert [r.action for r in mine] == ["key.revoked", "key.created", "tenant.created"]
        older = audit.page(conn, audit.AuditFilter(tenant_id=tenant, before_id=mine[0].id), 1)
        assert [r.action for r in older] == ["key.created"]
        later = audit.page(conn, audit.AuditFilter(since=datetime.now(UTC) + timedelta(hours=1)), 10)
        assert later == []


def test_the_service_roles_may_not_rewrite_or_delete_the_log() -> None:
    from specivo_speech.store import roles

    for role, grants in roles.MATRIX.items():
        grant = grants.get("audit_log")
        if grant is None:
            continue
        assert not grant.update and not grant.delete, role
        assert grant.insert == roles.AUDIT_INSERT
        assert not {"id", "at", "db_role"} & set(grant.insert)
