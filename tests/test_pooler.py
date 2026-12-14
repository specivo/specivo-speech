"""PgBouncer in front of the database: run leases, sweeps that never overlap, no prepared
statements, concurrent migrations, the roles' SCRAM logins, polling instead of LISTEN, the
doctor's detection, and many transactions through a small pool.

Run through PgBouncer with ``make test-pgbouncer`` (transaction mode) and ``make
test-pgbouncer PGBOUNCER_MODE=session``; the tests that need a pooler skip on the direct
test database, the others run everywhere.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.pool import NullPool

from specivo_speech.blob.sweep import SweepLoop
from specivo_speech.core.settings import DaemonSettings
from specivo_speech.doctor import Status
from specivo_speech.doctor import database as doctor_db
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.wakeup import ListeningWaiter, PollingWaiter, make_waiter
from specivo_speech.store import guard, migrate, roles
from specivo_speech.store.engine import begin, make_async_engine, make_sync_engine
from specivo_speech.store.leases import RunLease
from specivo_speech.store.notify import probe_delivery
from specivo_speech.store.repos import leases
from tests.conftest import (
    TEST_DIRECT_DATABASE_URL,
    TEST_POOLER,
    database_env,
    database_settings,
    make_direct_engine,
    reset_schema,
)

pytestmark = pytest.mark.pgbouncer

needs_pooler = pytest.mark.skipif(not TEST_POOLER, reason="needs PgBouncer (make test-pgbouncer)")
needs_transaction_pooler = pytest.mark.skipif(TEST_POOLER != "transaction", reason="needs a transaction pooler")


# --- run leases -------------------------------------------------------------------------------


def test_one_holder_gets_the_lease(db: Engine) -> None:
    first, second = RunLease("test_run", 60, "holder-a"), RunLease("test_run", 60, "holder-b")
    assert first.try_take() and first.held
    assert not second.try_take() and not second.held
    assert first.try_take()  # its own holder renews it


def test_an_expired_lease_goes_to_the_next_holder(db: Engine) -> None:
    first, second = RunLease("test_run", 0.2, "holder-a"), RunLease("test_run", 60, "holder-b")
    assert first.try_take()
    assert not second.try_take()
    time.sleep(0.4)
    assert second.try_take()
    assert not first.try_take()


def test_release_frees_the_lease_at_once(db: Engine) -> None:
    first, second = RunLease("test_run", 3600, "holder-a"), RunLease("test_run", 60, "holder-b")
    assert first.try_take()
    first.release()
    assert not first.held
    assert second.try_take()


def test_a_holder_cannot_release_another_holders_lease(db: Engine) -> None:
    first = RunLease("test_run", 3600, "holder-a")
    assert first.try_take()
    with begin() as conn:
        assert leases.release(conn, "test_run", "holder-b") is False
    assert not RunLease("test_run", 60, "holder-b").try_take()
    with begin() as conn:
        [row] = leases.all_leases(conn)
    assert (row.name, row.holder) == ("test_run", "holder-a") and row.expires_at > row.acquired_at


class _Overlap:
    """A sweeper that counts how many of its runs are inside at once."""

    max_secs = 5.0

    def __init__(self) -> None:
        self.inside = 0
        self.most = 0
        self.runs = 0
        self._lock = threading.Lock()

    def run_once(self, stop: threading.Event | None = None) -> int:
        with self._lock:
            self.inside += 1
            self.runs += 1
            self.most = max(self.most, self.inside)
        time.sleep(0.05)
        with self._lock:
            self.inside -= 1
        return 1


def test_two_sweep_loops_never_run_at_once(db: Engine) -> None:
    """The regression the lease fixes: through a transaction pooler the session advisory
    lock let two housekeepers sweep together."""
    sweeper = _Overlap()
    loops = [SweepLoop(sweeper, 3600, lease=RunLease("test_sweep", 60, f"housekeeper-{i}")) for i in range(2)]

    def hammer(loop: SweepLoop) -> None:
        for _ in range(15):
            loop.run_now()

    threads = [threading.Thread(target=hammer, args=(loop,)) for loop in loops]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sweeper.most == 1
    assert sweeper.runs == sum(loop.runs for loop in loops) and sweeper.runs >= 2
    assert sum(loop.skipped for loop in loops) > 0


@needs_transaction_pooler
def test_the_session_lock_it_replaced_fails_behind_a_transaction_pooler(db: Engine) -> None:
    """Two clients both 'hold' one session advisory lock through PgBouncer in transaction
    mode: the second lands on the server connection where the first left it."""
    key = 721_190_009  # below 2**32: pg_locks shows it as objid
    engine = make_sync_engine(database_settings(), poolclass=NullPool)
    direct = make_direct_engine()
    try:
        with guard.unguarded(), engine.connect() as a, engine.connect() as b:
            a = a.execution_options(isolation_level="AUTOCOMMIT")
            b = b.execution_options(isolation_level="AUTOCOMMIT")
            got = [a.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar_one()]
            got.append(b.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar_one())
        assert got == [True, True]
    finally:
        with guard.unguarded(), direct.begin() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_locks "
                    "WHERE locktype = 'advisory' AND objid = :k AND pid <> pg_backend_pid()"
                ),
                {"k": key},
            )
        engine.dispose()
        direct.dispose()


# --- statements -------------------------------------------------------------------------------


def test_no_prepared_statement_errors_over_many_pooled_connections(db: Engine) -> None:
    """psycopg prepares nothing (``prepare_threshold=None``), so nothing depends on
    PgBouncer's own prepared-statement support (``max_prepared_statements=0`` in the tests)."""
    engine = make_sync_engine(database_settings(), pool_size=6, max_overflow=0)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            for _ in range(20):
                with guard.unguarded(), engine.begin() as conn:
                    assert conn.execute(select(text("1")).where(text("1 = :one")), {"one": 1}).scalar_one() == 1
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(6)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
    finally:
        engine.dispose()
    assert errors == []


def test_the_statement_check_refuses_session_state(db: Engine, store_engines: Engine) -> None:
    for statement in ("SET search_path TO public", "SELECT pg_advisory_lock(1)", "LISTEN speech_test"):
        with pytest.raises(guard.SessionStateError), store_engines.connect() as conn:
            conn.execute(text(statement))
    with store_engines.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '5s'"))
        conn.execute(text("SELECT pg_advisory_xact_lock(1)"))


@pytest.mark.skipif(
    TEST_POOLER == "session",
    reason="in session mode a client keeps its server connection: 40 open clients need 40 of them",
)
def test_forty_transactions_through_a_small_pool(db: Engine) -> None:
    """40 concurrent API-style transactions: PgBouncer queues them on its 8 server
    connections; every one succeeds within the pool timeout."""

    async def main() -> list[int]:
        engine = make_async_engine(database_settings(), pool_size=40, max_overflow=0, pool_timeout=10)

        async def one(i: int) -> int:
            async with engine.begin() as conn:
                await conn.execute(text("SELECT pg_sleep(0.05)"))
                return (await conn.execute(text("SELECT :i"), {"i": i})).scalar_one()

        try:
            with guard.unguarded():
                return await asyncio.wait_for(asyncio.gather(*(one(i) for i in range(40))), 30)
        finally:
            await engine.dispose()

    assert sorted(asyncio.run(main())) == list(range(40))


# --- migrations -------------------------------------------------------------------------------


def _migrate_together(env: dict[str, str], count: int = 3) -> list[tuple[int, str]]:
    code = "from specivo_speech.store.migrate import run_migrations; run_migrations()"
    procs = [
        subprocess.Popen([sys.executable, "-c", code], env=env, stderr=subprocess.PIPE, text=True) for _ in range(count)
    ]
    try:
        return [(p.returncode, err) for p in procs for _, err in [p.communicate(timeout=180)]]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()


@pytest.mark.parametrize("path", ["through DATABASE_URL", "through MIGRATION_DATABASE_URL"])
def test_concurrent_migrations(store_engines: Engine, path: str) -> None:
    env = {**os.environ, **database_env()}
    env.pop("MIGRATION_DATABASE_URL", None)
    if path == "through MIGRATION_DATABASE_URL":
        env["MIGRATION_DATABASE_URL"] = TEST_DIRECT_DATABASE_URL
    direct = make_direct_engine()
    try:
        migrate.downgrade(direct, "base")
        results = _migrate_together(env)
        assert [rc for rc, _ in results] == [0, 0, 0], results
        assert migrate.current_revision(direct) == migrate.head_revision()
    finally:
        direct.dispose()
        reset_schema(store_engines)


# --- roles: SCRAM through the pooler ----------------------------------------------------------

PREFIX = f"sppool{os.getpid()}_"
PASSWORD = "pooler-test-password-0123456789"
_PROCESSES = {"api": "api", "daemon": "worker", "media": "media", "realtime": "realtime", "housekeeper": "housekeeper"}


def _drop(conn: Any, names: Any) -> None:
    for name in names:
        if conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}).first():
            conn.execute(text(f'DROP OWNED BY "{name}"'))
            conn.execute(text(f'DROP ROLE "{name}"'))


@pytest.fixture
def process_roles(db: Engine) -> Iterator[dict[str, str]]:
    names = roles.role_names(PREFIX)
    direct = make_direct_engine()
    try:
        with guard.unguarded(), direct.begin() as conn:
            _drop(conn, names.values())
            report = roles.apply(conn, PREFIX, passwords=dict.fromkeys(roles.ROLES, PASSWORD), create=True)
        assert sorted(report.verifiers) == sorted(names.values())
        yield names
    finally:
        with guard.unguarded(), direct.begin() as conn:
            _drop(conn, names.values())
            database = conn.execute(text("SELECT current_database()")).scalar_one()
            conn.execute(text(f'GRANT CONNECT, TEMPORARY ON DATABASE "{database}" TO PUBLIC'))
        direct.dispose()


@pytest.mark.parametrize("process", sorted(_PROCESSES))
def test_every_role_logs_in_and_has_exactly_its_rights(process_roles: dict[str, str], process: str) -> None:
    name = process_roles[_PROCESSES[process]]
    engine = make_sync_engine(database_settings(name, PASSWORD), poolclass=NullPool)
    try:
        with guard.unguarded(), engine.connect() as conn:
            me = doctor_db.who(conn)
            assert me is not None and me.user == name
            result = doctor_db.role(conn, _PROCESSES[process], me, PREFIX)
        assert result.status is Status.PASS, result.detail
    finally:
        engine.dispose()


def test_the_userlist_holds_the_verifiers_the_server_has(db: Engine, tmp_path) -> None:
    from specivo_speech.cli.roles import write_userlist

    direct = make_direct_engine()
    try:
        with guard.unguarded(), direct.connect() as conn:
            verifier = roles.scram_verifier(conn, "speech_api", PASSWORD)
    finally:
        direct.dispose()
    assert roles.scram_matches(verifier, PASSWORD) and not roles.scram_matches(verifier, PASSWORD + "x")
    path = tmp_path / "userlist.txt"
    write_userlist(path, {"speech_api": verifier, "speech_worker": verifier})
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_text() == f'"speech_api" "{verifier}"\n"speech_worker" "{verifier}"\n'
    assert roles.parse_userlist(path.read_text()) == {"speech_api": verifier, "speech_worker": verifier}
    with pytest.raises(ValueError):
        roles.userlist({"speech_api": "md5abc"})


def test_the_userlist_keeps_other_users_lines(tmp_path) -> None:
    """Only this deployment's roles are replaced: another service's users and comments stay."""
    from specivo_speech.cli.roles import write_userlist

    verifier = "SCRAM-SHA-256$4096:c2FsdA==$c3RvcmVk:c2VydmVy"
    path = tmp_path / "userlist.txt"
    path.write_text('; another service\n"billing_app" "SCRAM-SHA-256$4096:b3RoZXI=$eA==:eQ=="\n"speech_api" "old"\n')
    write_userlist(path, {"speech_api": verifier}, ours=["speech_api", "speech_worker"])
    content = path.read_text()
    assert '"billing_app" "SCRAM-SHA-256$4096:b3RoZXI=$eA==:eQ=="' in content
    assert "; another service" in content
    assert f'"speech_api" "{verifier}"' in content and '"speech_api" "old"' not in content
    assert path.stat().st_mode & 0o777 == 0o600


def _role_args(**flags: Any) -> Any:
    import argparse

    return argparse.Namespace(**{"create": False, "rotate": False, "pgbouncer_userlist": None, **flags})


def test_an_existing_role_needs_its_password_variable(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """--pgbouncer-userlist (or --rotate) never gives an existing role a random password,
    not even on a terminal."""
    from specivo_speech.cli import roles as cli_roles

    for role in roles.ROLES:
        monkeypatch.delenv(f"SPEECH_DB_PASSWORD_{role.upper()}", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    for flags in ({"pgbouncer_userlist": tmp_path / "u.txt"}, {"rotate": True}):
        with pytest.raises(ValueError, match="SPEECH_DB_PASSWORD_API"):
            cli_roles._passwords(_role_args(**flags), set(), "speech_")
    # A role being created may get a random one on a terminal (printed once).
    missing = set(roles.role_names("speech_").values())
    chosen, printed = cli_roles._passwords(_role_args(create=True), missing, "speech_")
    assert set(chosen) == set(printed) == set(roles.ROLES)


def test_the_auth_query_function_returns_only_this_deployments_roles(process_roles: dict[str, str]) -> None:
    from sqlalchemy.dialects import postgresql

    quote = postgresql.dialect().identifier_preparer.quote
    lookup = roles.role_name(PREFIX, roles.PGBOUNCER_ROLE)
    lookalike = f"{PREFIX}lookalike"
    direct = make_direct_engine()
    try:
        with guard.unguarded(), direct.begin() as conn:
            conn.execute(text(f"CREATE ROLE \"{lookalike}\" LOGIN PASSWORD 'x-0123456789'"))
            for statement in roles.pgbouncer_auth_query_statements(PREFIX, quote):
                conn.execute(text(statement))
        with guard.unguarded(), direct.connect() as conn:
            found = {
                name: conn.execute(text("SELECT usename FROM pgbouncer.user_lookup(:n)"), {"n": name}).scalar()
                for name in [process_roles["api"], lookalike, lookup, "transcribe"]
            }
        assert found == {process_roles["api"]: process_roles["api"], lookalike: None, lookup: None, "transcribe": None}
        # An existing schema is never taken over.
        with pytest.raises(Exception, match="already exists"), guard.unguarded(), direct.begin() as conn:
            for statement in roles.pgbouncer_auth_query_statements(f"{PREFIX}x", quote)[1:2]:
                conn.execute(text(statement))
    finally:
        with guard.unguarded(), direct.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS pgbouncer CASCADE"))
            conn.execute(text(f'DROP ROLE IF EXISTS "{lookalike}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{lookup}"'))
        direct.dispose()


def test_grant_with_a_userlist_keeps_a_matching_verifier(process_roles: dict[str, str]) -> None:
    """A verifier already in the auth_file that matches the password is set again: a running
    PgBouncer that holds it keeps working without a reload."""
    direct = make_direct_engine()
    passwords = dict.fromkeys(roles.ROLES, PASSWORD)
    try:
        with guard.unguarded(), direct.begin() as conn:
            first = roles.apply(conn, PREFIX, passwords=passwords).verifiers
        with guard.unguarded(), direct.begin() as conn:
            again = roles.apply(conn, PREFIX, passwords=passwords, reuse=first).verifiers
            fresh = roles.apply(conn, PREFIX, passwords=passwords).verifiers
    finally:
        direct.dispose()
    assert again == first
    assert all(fresh[name] != first[name] for name in first)


# --- wake-ups ---------------------------------------------------------------------------------


def test_a_transaction_pooler_makes_the_worker_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUEUE_LISTEN", raising=False)
    engine = make_sync_engine(database_settings(), poolclass=NullPool)
    try:
        polling = make_waiter(QueueConfig.from_settings(DaemonSettings(DATABASE_POOLER="transaction")), engine)
        listening = make_waiter(QueueConfig.from_settings(DaemonSettings(DATABASE_POOLER="session")), engine)
    finally:
        engine.dispose()
    assert isinstance(polling, PollingWaiter) and isinstance(listening, ListeningWaiter)
    listening.close()
    stop = threading.Event()
    started = time.monotonic()
    assert polling.wait(0.2, stop) is False
    assert time.monotonic() - started >= 0.2


# --- doctor -----------------------------------------------------------------------------------


@needs_pooler
def test_doctor_detects_the_pooler_mode(db: Engine) -> None:
    engine = make_sync_engine(database_settings(), poolclass=NullPool)
    try:
        with guard.unguarded():
            first, _ = doctor_db.backend_pids(engine)
            delivered = probe_delivery(engine, timeout=2)
            with engine.connect() as conn:
                _, server_port = doctor_db.ports(conn)
    finally:
        engine.dispose()
    url_port = database_settings().address().port
    if TEST_POOLER == "transaction":
        assert doctor_db.pooler("none", first, url_port, server_port).status is Status.FAIL
        assert doctor_db.pooler("transaction", first, url_port, server_port).status is Status.PASS
        assert doctor_db.queue_listen(True, delivered, 5).status is Status.FAIL
    else:
        assert doctor_db.pooler("none", first, url_port, server_port).status is Status.WARN  # an intermediary
        assert doctor_db.pooler("session", first, url_port, server_port).status is Status.PASS
        assert doctor_db.queue_listen(True, delivered, 5).status is Status.PASS


def test_doctor_sees_no_pooler_on_the_direct_database(db: Engine) -> None:
    engine = make_direct_engine()
    try:
        with guard.unguarded():
            first, _ = doctor_db.backend_pids(engine)
            assert probe_delivery(engine, timeout=2) is True
    finally:
        engine.dispose()
    assert len(set(first)) == 1
