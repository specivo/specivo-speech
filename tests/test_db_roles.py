"""The database roles of the processes: created with SCRAM verifiers, granted exactly the
matrix of ``store.roles``, and refused by PostgreSQL beyond it (each role tries what it
may not). The role guard (``tests/role_guard.py``) shows the other side: every statement
the processes run in this suite is within the matrix."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.pool import NullPool

from specivo_speech.store import guard, migrate, roles
from specivo_speech.store.engine import make_sync_engine
from tests import role_guard
from tests.conftest import database_env, database_settings

# Also run through PgBouncer (make test-pgbouncer).
pytestmark = pytest.mark.pgbouncer

# Roles are cluster-wide: a prefix of the tests' own, every role dropped afterwards.
PREFIX = f"sptest{os.getpid()}_"
PASSWORD = "role-test-password-0123456789"


def _drop(conn, names) -> None:
    for name in names:
        if conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}).first():
            conn.execute(text(f'DROP OWNED BY "{name}"'))
            conn.execute(text(f'DROP ROLE "{name}"'))


@pytest.fixture(scope="module")
def granted(store_engines: Engine) -> Iterator[dict[str, str]]:
    names = roles.role_names(PREFIX)
    with guard.unguarded(), store_engines.begin() as conn:
        _drop(conn, names.values())
        report = roles.apply(conn, PREFIX, passwords=dict.fromkeys(roles.ROLES, PASSWORD), create=True)
    assert sorted(report.created) == sorted(names.values()) == sorted(report.granted)
    yield names
    with guard.unguarded(), store_engines.begin() as conn:
        _drop(conn, names.values())
        # ``apply`` narrowed the test database's PUBLIC rights: other tests' roles need them.
        database = conn.execute(text("SELECT current_database()")).scalar_one()
        conn.execute(text(f'GRANT CONNECT, TEMPORARY ON DATABASE "{database}" TO PUBLIC'))


def _engine_as(name: str) -> Engine:
    return make_sync_engine(database_settings(name, PASSWORD), poolclass=NullPool)


def _refused(name: str, sql: str) -> bool:
    eng = _engine_as(name)
    try:
        with guard.unguarded(), eng.begin() as conn:
            conn.execute(text(sql))
    except ProgrammingError as exc:
        return "permission denied" in str(exc)
    finally:
        eng.dispose()
    return False


def test_the_roles_log_in_with_scram_and_hold_no_attributes(granted: dict[str, str], store_engines) -> None:
    with guard.unguarded(), store_engines.connect() as conn:
        for name in granted.values():
            row = conn.execute(
                text(
                    "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolinherit, "
                    "rolcanlogin "
                    "FROM pg_roles WHERE rolname = :n"
                ),
                {"n": name},
            ).one()
            assert tuple(row) == (False, False, False, False, False, False, True)
            secret = conn.execute(text("SELECT rolpassword FROM pg_authid WHERE rolname = :n"), {"n": name}).scalar()
            assert secret.startswith("SCRAM-SHA-256$") and PASSWORD not in secret


def test_each_role_holds_exactly_the_matrix(granted: dict[str, str], store_engines) -> None:
    with guard.unguarded(), store_engines.connect() as conn:
        for role, name in granted.items():
            found = roles.drift(conn, role, name)
            assert (found.lacking, found.extra) == ([], []), role


def test_a_process_role_starts_with_a_current_schema(granted: dict[str, str]) -> None:
    eng = _engine_as(granted["api"])
    try:
        migrate.prepare_schema(False, eng)
    finally:
        eng.dispose()


def test_the_doctor_survives_a_role_that_may_not_read_the_workers(
    granted: dict[str, str], store_engines, environ, monkeypatch
) -> None:
    """``inference_pools`` fails alone: the role check names the missing right, the rest runs."""
    from specivo_speech.cli import doctor
    from specivo_speech.doctor import Status

    role = granted["api"]
    for name, value in database_env(role, PASSWORD).items():
        environ.setenv(name, value)
    environ.setenv("DB_ROLE_PREFIX", PREFIX)
    settings = doctor._settings("api")
    eng = _engine_as(role)
    monkeypatch.setattr("specivo_speech.store.engine._sync", eng)
    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text(f'REVOKE SELECT ON workers FROM "{role}"'))
    try:
        with guard.unguarded():
            found = {r.name: r for r in doctor.database_checks("api", settings)}
    finally:
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text(f'GRANT SELECT ON workers TO "{role}"'))
        eng.dispose()
    assert found["inference_pools"].status is Status.FAIL
    assert "InsufficientPrivilege" in found["inference_pools"].detail
    assert found["db_role"].status is Status.FAIL and "workers" in found["db_role"].detail
    assert found["schema"].status is Status.PASS
    assert {"db_connections", "db_role_timeouts"} <= set(found)


def test_a_process_role_migrating_on_start_leaves_the_grants_to_the_owner(granted: dict[str, str]) -> None:
    """MIGRATE_ON_START with a data role: at head nothing to do, and no REVOKE it may not run."""
    eng = _engine_as(granted["api"])
    try:
        migrate.prepare_schema(True, eng)
        assert migrate.refresh_grants(eng) == []
    finally:
        eng.dispose()


# What each role may not do, and PostgreSQL refuses.
FORBIDDEN = {
    "media": [
        "SELECT * FROM api_keys",
        "SELECT sha256 FROM transcripts",
        "SELECT languages FROM transcripts",
        "UPDATE transcripts SET deleted_at = now() RETURNING sha256",
        "UPDATE transcripts SET expires_at = NULL",
        "INSERT INTO transcripts (id, deleted_at) VALUES (gen_random_uuid(), now())",
        "DELETE FROM transcripts",
        "SELECT * FROM webhook_endpoints",
        "SELECT * FROM webhook_send_buckets",
        "SELECT * FROM idempotency_keys",
        "SELECT * FROM audit_log",
        "INSERT INTO audit_log (actor_kind, action) VALUES ('system', 'key.created')",
        "UPDATE tenants SET status = 'active'",
        "DELETE FROM files",
        "DELETE FROM usage_records",
        "INSERT INTO jobs (id) VALUES (gen_random_uuid())",
        "SELECT audit_log_expire(10)",
        "SELECT audit_log_clear_addresses(gen_random_uuid())",
        "INSERT INTO outbox_events (id, type, dispatched_at) VALUES (gen_random_uuid(), 'job.succeeded', now())",
        "INSERT INTO usage_records (kind, at) VALUES ('conversion', now())",
        "INSERT INTO usage_records (kind, location, cost_micros) VALUES ('remote_call', 'remote', 1)",
        "UPDATE outbox_events SET payload = '{}'",
        "CREATE TABLE probe (x int)",
    ],
    "worker": [
        "SELECT key_hash FROM api_keys",
        "SELECT * FROM api_keys",
        "UPDATE api_keys SET remote_allowed = true",
        "SELECT * FROM api_keys",
        "SELECT * FROM webhook_endpoints",
        "SELECT * FROM audit_log",
        "UPDATE tenants SET quotas = '{}'",
        "DELETE FROM jobs",
        "DELETE FROM transcripts",
        "UPDATE transcripts SET expires_at = NULL",
        "DELETE FROM usage_records",
        "INSERT INTO usage_records (kind, at) VALUES ('transcription', now())",
        "INSERT INTO outbox_events (id, type, dispatched_at) VALUES (gen_random_uuid(), 'job.succeeded', now())",
        "INSERT INTO audit_log (actor_kind, action) VALUES ('cli', 'key.created')",
        "SELECT audit_log_clear_addresses(gen_random_uuid())",
        "TRUNCATE jobs",
    ],
    "api": [
        "SELECT sealed_secret FROM vendor_credentials",
        "SELECT sealed_secret FROM deployment_vendor_credentials",
        "UPDATE api_keys SET revoked_at = now()",
        "UPDATE api_keys SET scopes = '{}'",
        "INSERT INTO api_keys (id) VALUES (gen_random_uuid())",
        "UPDATE tenants SET status = 'active'",
        "UPDATE webhook_send_buckets SET tenant_id = gen_random_uuid()",
        "DELETE FROM webhook_send_buckets",
        "UPDATE audit_log SET action = 'key.created'",
        "DELETE FROM audit_log",
        "INSERT INTO audit_log (db_role, actor_kind, action) VALUES ('nobody', 'system', 'key.created')",
        "INSERT INTO audit_log (at, actor_kind, action) VALUES (now(), 'system', 'key.created')",
        "INSERT INTO audit_log (actor_kind, action) VALUES ('cli', 'key.created')",
        "SELECT * FROM audit_settings",
        "SELECT audit_log_expire(10)",
        "SELECT audit_log_clear_addresses(gen_random_uuid())",
        "SELECT audit_media_tool_killed(gen_random_uuid(), gen_random_uuid(), 'cpu')",
        "DELETE FROM files",
        "DELETE FROM usage_records",
        "TRUNCATE tenants",
    ],
    "realtime": [
        "SELECT * FROM jobs",
        "SELECT * FROM files",
        "SELECT * FROM transcripts",
        "SELECT * FROM webhook_send_buckets",
        "SELECT * FROM audit_log",
        "INSERT INTO audit_log (actor_kind, action) VALUES ('cli', 'key.created')",
        "UPDATE api_keys SET scopes = '{}'",
        "DELETE FROM usage_records",
    ],
    "housekeeper": [
        "UPDATE audit_log SET action = 'key.created'",
        "UPDATE audit_log SET ip = NULL",
        "INSERT INTO audit_log (actor_kind, action) VALUES ('cli', 'key.created')",
        "DELETE FROM audit_log",
        "UPDATE audit_settings SET retention_days = 30",
        "INSERT INTO api_keys (id) VALUES (gen_random_uuid())",
        "UPDATE api_keys SET scopes = '{}'",
        "UPDATE usage_records SET audio_ms = 0",
        "INSERT INTO usage_records (kind) VALUES ('recognize')",
        "CREATE TABLE probe (x int)",
    ],
}


@pytest.mark.parametrize(("role", "sql"), [(r, s) for r, sqls in FORBIDDEN.items() for s in sqls])
def test_a_role_is_refused_what_the_matrix_leaves_out(granted: dict[str, str], role: str, sql: str) -> None:
    assert _refused(granted[role], sql), f"{role} may run: {sql}"


def test_the_column_grants_cover_what_the_remote_engines_read(granted: dict[str, str], north) -> None:
    """The API stores and lists credentials without reading a sealed secret; the worker
    reads the sealed secret and the submitting key's remote permission (those columns)."""
    from specivo_speech.core import keys as keygen
    from specivo_speech.core.ids import new_id
    from specivo_speech.store.repos import keys, vendor_credentials
    from specivo_speech.store.repos.vendor_credentials import NewCredential
    from tests.conftest import store_key

    key_id = store_key(north, keygen.KEY_PREFIX + "north-roles-remote-key-000000000", ["batch"])
    api = _engine_as(granted["api"])
    worker = _engine_as(granted["worker"])
    try:
        with guard.unguarded(), api.begin() as conn:
            new = NewCredential(new_id(), "example-cloud", "https://api.example.com/v1", "v1.k.sealed")
            vendor_credentials.put(conn, north.context, new)
            again = vendor_credentials.put(
                conn,
                north.context,
                NewCredential(new_id(), "example-cloud", "https://api.example.com/v1", "v1.k.sealed"),
            )
            assert again.sealed_secret is None
            assert vendor_credentials.by_vendor(conn, north.context, own=True)["example-cloud"].id == again.id
            assert vendor_credentials.of_scope(conn, north.context, "example-cloud", "tenant") is not None
        with guard.unguarded(), worker.begin() as conn:
            found = vendor_credentials.of_scope(conn, north.context, "example-cloud", "tenant", sealed=True)
            assert found is not None and found.sealed_secret == "v1.k.sealed"
            assert keys.remote_still_allowed(conn, north.context, key_id) is False
        with guard.unguarded(), api.begin() as conn:
            assert vendor_credentials.delete_own(conn, north.context, again.id) is not None
    finally:
        api.dispose()
        worker.dispose()


@pytest.mark.parametrize("role", ["media", "worker"])
def test_a_worker_stores_a_retimed_transcript_and_deletes_the_old_one(
    granted: dict[str, str], north, role: str
) -> None:
    """The statements of an edit with ``retime_transcript_id`` and ``delete_source`` (added in
    0.4.0), as the role itself."""
    from specivo_speech.core.ids import new_id
    from specivo_speech.store.repos import transcripts
    from specivo_speech.workers import edit_transcript
    from tests import helpers

    job_id = helpers.running_conversion(north)
    new = transcripts.NewTranscript(new_id(), job_id, "k", 1, "ab", 2, 1, ["en"], 10, 1, keep_secs=60)
    eng = _engine_as(granted[role])
    try:
        with eng.begin() as conn:
            transcripts.create(conn, north.context, new)
            assert edit_transcript.find(conn, north.context, str(new.id)) is not None
            assert [g.id for g in transcripts.mark_deleted(conn, north.context, [new.id], by="api")] == [new.id]
    finally:
        eng.dispose()


def test_the_housekeeper_expires_audit_rows_only_through_the_function(granted: dict[str, str]) -> None:
    eng = _engine_as(granted["housekeeper"])
    try:
        with guard.unguarded(), eng.begin() as conn:
            assert conn.execute(text("SELECT audit_log_expire(10)")).scalar_one() >= 0
    finally:
        eng.dispose()


def test_a_schema_owner_that_is_no_superuser_writes_cli_rows(store_engines) -> None:
    """The trigger goes by who owns the table. The test database's owner is a superuser, so a
    plain role gets the table for the length of one transaction."""
    name = f"{PREFIX}plain_owner"
    with guard.unguarded(), store_engines.connect() as conn, conn.begin() as tx:
        conn.execute(text(f'CREATE ROLE "{name}"'))
        conn.execute(text(f'GRANT INSERT, SELECT ON audit_log TO "{name}"'))
        conn.execute(text(f'GRANT USAGE, CREATE ON SCHEMA public TO "{name}"'))
        conn.execute(text("SELECT set_config('role', :name, true)"), {"name": name})
        with pytest.raises(ProgrammingError, match="only the schema owner"), conn.begin_nested():
            conn.execute(text("INSERT INTO audit_log (actor_kind, action) VALUES ('cli', 'key.created')"))
        conn.execute(text("SELECT set_config('role', 'none', true)"))
        conn.execute(text(f'ALTER TABLE audit_log OWNER TO "{name}"'))
        conn.execute(text("SELECT set_config('role', :name, true)"), {"name": name})
        conn.execute(text("INSERT INTO audit_log (actor_kind, action) VALUES ('cli', 'key.created')"))
        tx.rollback()


def _audit_rows(store_engines, columns: str) -> list[tuple]:
    with guard.unguarded(), store_engines.connect() as conn:
        return [tuple(row) for row in conn.execute(text(f"SELECT {columns} FROM audit_log ORDER BY id"))]


def test_the_housekeeper_clears_addresses_of_a_purged_tenant_only(granted, store_engines, north) -> None:
    from specivo_speech.store.repos import audit

    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text("DELETE FROM audit_log"))
        conn.execute(
            text("INSERT INTO audit_log (tenant_id, actor_kind, action, ip) VALUES (:t, 'key', 'a.b', '192.0.2.7')"),
            {"t": north.id},
        )
    eng = _engine_as(granted["housekeeper"])
    try:
        with eng.begin() as conn:
            assert audit.clear_addresses(conn, north.context) == 0  # the tenant is active
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'deleting' WHERE id = :t"), {"t": north.id})
        with eng.begin() as conn:
            assert audit.clear_addresses(conn, north.context) == 1
            assert audit.clear_addresses(conn, north.context) == 0
    finally:
        eng.dispose()
    assert _audit_rows(store_engines, "tenant_id, actor_kind, action, ip") == [
        (north.id, "key", "a.b", None),
        (north.id, "system", "audit_log.addresses_cleared", None),
    ]


def test_the_housekeeper_leaves_a_trace_when_it_clears_an_active_tenants_addresses(
    granted, store_engines, north
) -> None:
    """The role may set a tenant's status, so it can pass the function's condition; the row the
    function writes is out of its reach."""
    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text("DELETE FROM audit_log"))
        conn.execute(
            text("INSERT INTO audit_log (tenant_id, actor_kind, action, ip) VALUES (:t, 'key', 'a.b', '192.0.2.7')"),
            {"t": north.id},
        )
    eng = _engine_as(granted["housekeeper"])
    try:
        with guard.unguarded(), eng.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'deleting' WHERE id = :t"), {"t": north.id})
            assert conn.execute(text("SELECT audit_log_clear_addresses(:t)"), {"t": north.id}).scalar_one() == 1
            conn.execute(text("UPDATE tenants SET status = 'active' WHERE id = :t"), {"t": north.id})
        for statement in ("DELETE FROM audit_log", "UPDATE audit_log SET details = '{}'"):
            with guard.unguarded(), pytest.raises(ProgrammingError, match="permission denied"), eng.begin() as conn:
                conn.execute(text(statement))
    finally:
        eng.dispose()
    rows = _audit_rows(store_engines, "db_role, tenant_id, actor_kind, action, target_kind, target_id, details")
    assert rows[1:] == [
        (
            *(granted["housekeeper"], north.id, "system", "audit_log.addresses_cleared", "tenant", str(north.id)),
            {"rows": 1},
        )
    ]


def test_the_media_role_records_a_killed_tool_only_through_the_function(granted, store_engines, north) -> None:
    from specivo_speech.store.repos import audit
    from tests import helpers

    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text("DELETE FROM audit_log"))
    job = helpers.running_conversion(north)
    eng = _engine_as(granted["media"])
    try:
        with eng.begin() as conn:
            assert audit.record_tool_killed(conn, north.context, job, "memory")
        with pytest.raises(DBAPIError, match="unknown reason"), eng.begin() as conn:
            audit.record_tool_killed(conn, north.context, job, "free text of a worker")
    finally:
        eng.dispose()
    assert _audit_rows(store_engines, "db_role, tenant_id, actor_kind, action, target_kind, target_id, details") == [
        (granted["media"], north.id, "system", "media.tool_killed", "job", str(job), {"limit": "memory"})
    ]


def test_the_hourly_limit_of_killed_tools_holds_with_concurrent_workers(granted, store_engines, north) -> None:
    """Every worker is in its transaction before the first one writes, and stays in it a while
    after: without the function's lock each would count the rows before the others' commit."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from specivo_speech.store.repos import audit
    from tests import helpers

    workers = audit.TOOL_KILLED_PER_HOUR + 6
    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text("DELETE FROM audit_log"))
    job = helpers.running_conversion(north)
    ready = threading.Barrier(workers, timeout=30)

    def work(_: int) -> bool:
        ready.wait()
        with eng.begin() as conn:
            written = audit.record_tool_killed(conn, north.context, job, "cpu")
            time.sleep(0.05)
            return written

    eng = _engine_as(granted["media"])
    try:
        with ThreadPoolExecutor(workers) as pool:
            written = list(pool.map(work, range(workers)))
    finally:
        eng.dispose()
    assert written.count(True) == audit.TOOL_KILLED_PER_HOUR
    assert len(_audit_rows(store_engines, "id")) == audit.TOOL_KILLED_PER_HOUR


def test_the_audit_row_names_the_writing_role(granted: dict[str, str], store_engines) -> None:
    eng = _engine_as(granted["api"])
    try:
        with guard.unguarded(), eng.begin() as conn:
            conn.execute(text("INSERT INTO audit_log (actor_kind, action) VALUES ('system', 'schema.migrated')"))
    finally:
        eng.dispose()
    with guard.unguarded(), store_engines.begin() as conn:
        role = conn.execute(text("SELECT db_role FROM audit_log ORDER BY id DESC LIMIT 1")).scalar_one()
        conn.execute(text("DELETE FROM audit_log"))
    assert role == granted["api"]


def test_grants_follow_a_migration(granted: dict[str, str], store_engines, monkeypatch) -> None:
    """Revoke a right; ``migrate`` gives it back (``refresh_grants`` after the upgrade)."""
    monkeypatch.setenv("DB_ROLE_PREFIX", PREFIX)
    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text(f'REVOKE SELECT ON jobs FROM "{granted["media"]}"'))
        conn.execute(text(f'GRANT SELECT ON api_keys TO "{granted["media"]}"'))
    migrate.run_migrations(store_engines)
    with guard.unguarded(), store_engines.connect() as conn:
        assert roles.drift(conn, "media", granted["media"]) == roles.Drift([], [])


def test_the_roles_command(granted: dict[str, str], store_engines, monkeypatch, capsys) -> None:
    from specivo_speech.cli import roles as cli

    monkeypatch.setenv("DB_ROLE_PREFIX", PREFIX)
    assert cli.main(["list"]) == 0
    assert capsys.readouterr().out.count(" ok") == len(roles.ROLES)
    assert cli.main(["sql"]) == 0
    printed = capsys.readouterr().out
    assert "PASSWORD" not in printed and PASSWORD not in printed
    assert "REVOKE CONNECT, TEMPORARY ON DATABASE" in printed
    monkeypatch.setenv("SPEECH_DB_PASSWORD_MEDIA", PASSWORD)
    assert cli.main(["grant", "--rotate"]) == 1  # the other roles have no password given (no terminal)
    for role in roles.ROLES:
        monkeypatch.setenv(f"SPEECH_DB_PASSWORD_{role.upper()}", PASSWORD)
    assert cli.main(["grant", "--rotate"]) == 0
    out = capsys.readouterr().out
    assert PASSWORD not in out and out.count("new password for") == len(roles.ROLES)
    from tests.test_audit_log import audit_rows

    [row] = audit_rows("roles.granted")[-1:]
    assert sorted(row.details["passwords_set"]) == sorted(granted.values())
    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text("DELETE FROM audit_log"))


@pytest.mark.parametrize("prefix", ["", "Speech_", "1x", "a-b", "x" * 32, 'x"; DROP ROLE y; --'])
def test_a_prefix_that_is_not_a_plain_name_is_refused(prefix: str) -> None:
    with pytest.raises(ValueError):
        roles.role_names(prefix)


def test_a_verifier_that_is_not_scram_is_refused() -> None:
    quote = lambda n: f'"{n}"'  # noqa: E731
    with pytest.raises(ValueError):
        roles.create_statement("speech_api", "plain-password", quote)
    with pytest.raises(ValueError):
        roles.password_statement("speech_api", "SCRAM-SHA-256$4096:a$b:c' OR '1", quote)


# -- the role guard itself ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("api/v1/services/files.py", ("api",)),
        ("api/v1/security.py", ("api", "realtime")),
        ("realtime/usage.py", ("realtime",)),
        ("webhooks/dispatch.py", ("housekeeper",)),
        ("blob/sweep.py", ("housekeeper",)),
        ("workers/transcribe_job.py", ("worker",)),
        ("workers/media_job.py", ("media", "worker")),
        ("queue/claims.py", ("media", "worker")),
        ("cli/keys.py", ()),
        ("store/repos/jobs.py", None),
    ],
)
def test_the_guard_attributes_modules_to_processes(module: str, expected) -> None:
    assert role_guard.process_of(module) == expected


def test_the_guard_works_out_the_rights_a_statement_needs() -> None:
    from sqlalchemy import insert, select, update
    from sqlalchemy.dialects import postgresql

    from specivo_speech.store.tables import api_keys, audit_log, jobs

    def needs(stmt):
        return role_guard.needs(str(stmt.compile(dialect=postgresql.dialect())), stmt)

    assert needs(select(jobs.c.id).with_for_update()) == {"jobs": {"SELECT", "LOCK"}}
    assert needs(update(api_keys).values(last_used_at=None).where(api_keys.c.id == None)) == {  # noqa: E711
        "api_keys": {"SELECT", "UPDATE(last_used_at)"}
    }
    assert needs(insert(audit_log).inline().values(actor_kind="cli", action="a.b")) == {
        "audit_log": {"INSERT(actor_kind)", "INSERT(action)"}
    }
    # without inline(), SQLAlchemy asks for the generated id back: that reads the table
    returning = needs(insert(audit_log).values(actor_kind="cli", action="a.b"))
    assert "SELECT" in returning["audit_log"]
    assert role_guard.missing("media", {"api_keys": {"SELECT"}}) == ["SELECT on api_keys"]
    assert role_guard.missing("api", {"api_keys": {"UPDATE(scopes)"}}) == ["UPDATE(scopes) on api_keys"]
    assert role_guard.missing("api", {"audit_log_expire": {"EXECUTE"}}) == ["EXECUTE on audit_log_expire"]
    assert role_guard.missing("media", {"audit_media_tool_killed": {"EXECUTE"}}) == []


def test_a_membership_or_attribute_beyond_the_matrix_fails_the_check(granted: dict[str, str], store_engines) -> None:
    """A NOINHERIT member of the owner holds no table right itself, yet ``SET ROLE`` reaches
    everything: the check names it, and the doctor fails."""
    from specivo_speech.doctor import Status
    from specivo_speech.doctor import database as checks

    media = granted["media"]
    with guard.unguarded(), store_engines.begin() as conn:
        owner = conn.execute(text("SELECT current_user")).scalar_one()
        conn.execute(text(f'GRANT "{owner}" TO "{media}"'))
        conn.execute(text(f'ALTER ROLE "{media}" CREATEDB'))
    try:
        with guard.unguarded(), store_engines.connect() as conn:
            found = roles.drift(conn, "media", media)
            assert found.escalation == ["attribute CREATEDB", f"member of {owner}"]
            assert (found.lacking, found.extra) == ([], [])
        eng = _engine_as(media)
        try:
            with guard.unguarded(), eng.connect() as conn:
                me = checks.who(conn)
                assert me is not None
                result = checks.role(conn, "media", me, PREFIX)
        finally:
            eng.dispose()
        assert result.status == Status.FAIL and owner in result.detail
    finally:
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text(f'REVOKE "{owner}" FROM "{media}"'))
            conn.execute(text(f'ALTER ROLE "{media}" NOCREATEDB'))


@pytest.mark.parametrize("prefix", ["speech_\n", "Speech_", "1speech_", "speech-"])
def test_a_role_prefix_outside_the_pattern_is_refused(prefix: str) -> None:
    from specivo_speech.core.settings_security import check_prefix

    with pytest.raises(ValueError, match="DB_ROLE_PREFIX"):
        check_prefix(prefix)


@pytest.fixture
def as_api_role(granted: dict[str, str], store_engines, environ, monkeypatch) -> Iterator[None]:
    """The process's database settings and engine are the API role's."""
    role = granted["api"]
    for name, value in database_env(role, PASSWORD, ENVIRONMENT="development").items():
        environ.setenv(name, value)
    eng = _engine_as(role)
    monkeypatch.setattr("specivo_speech.store.engine._sync", eng)
    with guard.unguarded():
        yield
    eng.dispose()


@pytest.mark.parametrize(
    ("argv", "denied"),
    [
        (["keys", "create", "--tenant", "x", "--create-tenant", "--name", "n", "--scopes", "read"], "table tenants"),
        (["tenants", "create", "somebody"], "table tenants"),
    ],
)
def test_an_owner_command_as_a_service_role_names_the_service_to_use(as_api_role, capfd, argv, denied) -> None:
    from specivo_speech.cli.main import main

    assert main(argv) == 1
    out, err = capfd.readouterr()
    assert out == "" and err.count("\n") == 1 and "Traceback" not in err and "INSERT" not in err
    assert err.startswith(f"specivo-speech {argv[0]}: permission denied for {denied}. ")
    assert f"run --rm --no-deps migrate specivo-speech {argv[0]}" in err and "`speech-migrate` in cpu-server" in err


def test_a_backfill_without_the_rights_gets_the_same_line(as_api_role, monkeypatch, capsys) -> None:
    from specivo_speech.cli.main import main
    from specivo_speech.housekeeper import backfill
    from specivo_speech.store.engine import begin

    def run(limits, **kwargs) -> None:
        with begin() as conn:
            conn.execute(text("DELETE FROM usage_records"))

    monkeypatch.setattr(backfill, "run", run)
    assert main(["retention", "backfill"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("specivo-speech retention: permission denied for table usage_records. ")
    assert err.count("\n") == 1


@pytest.mark.parametrize(("command", "needs"), [("roles", "CREATEROLE"), ("migrate", "CREATE on"), ("keys", None)])
def test_the_line_says_what_the_owner_itself_may_lack(monkeypatch, capsys, command: str, needs: str | None) -> None:
    from specivo_speech.cli import main as cli

    class Denied(Exception):
        sqlstate = "42501"

    def fails(argv) -> int:
        raise ProgrammingError("CREATE", {}, Denied())

    monkeypatch.setitem(cli.COMMANDS, command, fails)
    assert cli.main([command]) == 1
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "This command runs as the schema owner" in said
    assert (needs in said) if needs else ("The owner needs" not in said)


def test_another_error_of_a_command_keeps_its_traceback(monkeypatch) -> None:
    from specivo_speech.cli import main as cli

    def fails(argv) -> int:
        raise ProgrammingError("SELECT 1", {}, Exception("no such table"))

    monkeypatch.setitem(cli.COMMANDS, "keys", fails)
    with pytest.raises(ProgrammingError):
        cli.main(["keys", "list"])
