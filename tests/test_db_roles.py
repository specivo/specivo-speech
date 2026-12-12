"""The database roles of the processes: created with SCRAM verifiers, granted exactly the
matrix of ``store.roles``, and refused by PostgreSQL beyond it (each role tries what it
may not). The role guard (``tests/role_guard.py``) shows the other side: every statement
the processes run in this suite is within the matrix."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.pool import NullPool

from specivo_speech.core.settings import DatabaseSettings
from specivo_speech.store import guard, migrate, roles
from specivo_speech.store.engine import make_sync_engine
from tests import role_guard
from tests.conftest import TEST_PG_HOST, TEST_PG_PORT, database_settings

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
    base = database_settings()
    settings = DatabaseSettings(
        ENVIRONMENT="development",
        POSTGRES_HOST=TEST_PG_HOST,
        POSTGRES_PORT=TEST_PG_PORT,
        POSTGRES_USER=name,
        POSTGRES_PASSWORD=PASSWORD,
        POSTGRES_DB=base.postgres_db,
    )
    return make_sync_engine(settings, poolclass=NullPool)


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
        "SELECT * FROM transcripts",
        "SELECT * FROM webhook_endpoints",
        "SELECT * FROM idempotency_keys",
        "SELECT * FROM audit_log",
        "INSERT INTO audit_log (actor_kind, action) VALUES ('system', 'key.created')",
        "UPDATE tenants SET status = 'active'",
        "DELETE FROM files",
        "INSERT INTO jobs (id) VALUES (gen_random_uuid())",
        "SELECT audit_log_expire(10)",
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
        "TRUNCATE jobs",
    ],
    "api": [
        "SELECT sealed_secret FROM vendor_credentials",
        "SELECT sealed_secret FROM deployment_vendor_credentials",
        "UPDATE api_keys SET revoked_at = now()",
        "UPDATE api_keys SET scopes = '{}'",
        "INSERT INTO api_keys (id) VALUES (gen_random_uuid())",
        "UPDATE tenants SET status = 'active'",
        "UPDATE audit_log SET action = 'key.created'",
        "DELETE FROM audit_log",
        "INSERT INTO audit_log (db_role, actor_kind, action) VALUES ('nobody', 'system', 'key.created')",
        "INSERT INTO audit_log (at, actor_kind, action) VALUES (now(), 'system', 'key.created')",
        "SELECT * FROM audit_settings",
        "SELECT audit_log_expire(10)",
        "DELETE FROM files",
        "TRUNCATE tenants",
    ],
    "realtime": [
        "SELECT * FROM jobs",
        "SELECT * FROM files",
        "SELECT * FROM transcripts",
        "SELECT * FROM audit_log",
        "UPDATE api_keys SET scopes = '{}'",
    ],
    "housekeeper": [
        "UPDATE audit_log SET action = 'key.created'",
        "DELETE FROM audit_log",
        "UPDATE audit_settings SET retention_days = 30",
        "INSERT INTO api_keys (id) VALUES (gen_random_uuid())",
        "UPDATE api_keys SET scopes = '{}'",
        "DELETE FROM usage_records",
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
            assert vendor_credentials.effective(conn, north.context, "example-cloud", own=True) is not None
        with guard.unguarded(), worker.begin() as conn:
            found = vendor_credentials.effective(conn, north.context, "example-cloud", own=True, sealed=True)
            assert found is not None and found.sealed_secret == "v1.k.sealed"
            assert keys.remote_still_allowed(conn, north.context, key_id) is False
        with guard.unguarded(), api.begin() as conn:
            assert vendor_credentials.delete_own(conn, north.context, again.id) is not None
    finally:
        api.dispose()
        worker.dispose()


def test_the_housekeeper_expires_audit_rows_only_through_the_function(granted: dict[str, str]) -> None:
    eng = _engine_as(granted["housekeeper"])
    try:
        with guard.unguarded(), eng.begin() as conn:
            assert conn.execute(text("SELECT audit_log_expire(10)")).scalar_one() >= 0
    finally:
        eng.dispose()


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
