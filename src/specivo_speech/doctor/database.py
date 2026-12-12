"""Checks of the database connection: reachable, schema current, the role's rights, TLS,
the pooler, LISTEN delivery, the connection budget, the migration path, the run leases and
the role's timeouts. Each check is a probe (reads the database) and a judgement (a plain
function of what the probe found)."""

from __future__ import annotations

import ipaddress
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import Connection, Engine, text

from specivo_speech.doctor import Result, failed, passed, skipped, warned

if TYPE_CHECKING:
    from specivo_speech.core.settings_database import DatabaseAddress
    from specivo_speech.store.roles import Drift

# The database role each process should connect as (``store.roles``).
ROLE_OF = {"api": "api", "daemon": "worker", "media": "media", "realtime": "realtime", "housekeeper": "housekeeper"}


@dataclass(frozen=True)
class Connected:
    """Who this process is on the database."""

    user: str
    superuser: bool
    owns_schema: bool  # owns the tables (the schema owner)
    owner_superuser: bool  # the tables' owner is a superuser


def who(conn: Connection) -> Connected | None:
    """None when the schema has no ``alembic_version`` (never migrated)."""
    row = conn.execute(
        text(
            "SELECT current_user, r.rolsuper, "
            "pg_has_role(current_user, c.relowner, 'USAGE'), o.rolsuper "
            "FROM pg_roles r, pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_roles o ON o.oid = c.relowner "
            "WHERE r.rolname = current_user AND n.nspname = 'public' AND c.relname = 'alembic_version'"
        )
    ).one_or_none()
    if row is None:
        return None
    return Connected(row[0], bool(row[1]), bool(row[2]), bool(row[3]))


def schema(current: str | None, head: str | None) -> Result:
    if current != head:
        return failed("schema", f"the schema is at {current or 'no revision'}, this version needs {head}")
    return passed("schema", f"the schema is at {head}")


def role(conn: Connection, process: str, me: Connected, prefix: str) -> Result:
    from specivo_speech.store import roles

    name = "db_role"
    if me.superuser:
        return failed(name, f"connects as a superuser ({me.user}): use {roles.role_name(prefix, ROLE_OF[process])}")
    expected = roles.role_name(prefix, ROLE_OF[process])
    if me.owns_schema:
        return warned(name, f"connects as the schema owner ({me.user}): use {expected} (`specivo-speech roles`)")
    if me.user != expected:
        return warned(name, f"connects as {me.user}, not {expected}: the rights were not checked")
    return _judge_drift(name, me.user, roles.drift(conn, ROLE_OF[process], me.user))


def _judge_drift(name: str, user: str, drift: Drift) -> Result:
    if drift.escalation:
        return failed(name, f"{user} can reach beyond its rights: {', '.join(drift.escalation[:5])}")
    if drift.lacking:
        return failed(name, f"{user} lacks {', '.join(drift.lacking[:5])}: run `specivo-speech roles grant`")
    if drift.extra:
        return warned(name, f"{user} holds more than it needs: {', '.join(drift.extra[:5])}")
    return passed(name, f"connects as {user} with exactly its rights")


def owner(me: Connected) -> Result:
    if me.owner_superuser:
        return warned("schema_owner", "the tables' owner is a superuser: give them a role of their own")
    return passed("schema_owner", "the tables' owner is not a superuser")


def unreachable(exc: BaseException) -> Result:
    return failed("database", f"cannot connect: {type(exc).__name__}")


def broken(exc: BaseException) -> Result:
    return failed("database", f"a database check failed: {type(exc).__name__}: {str(exc)[:200]}")


def not_postgresql() -> Result:
    return skipped("db_role", "not PostgreSQL")


# -- the connection: TLS, pooler, wake-ups, connection budget, migration path ----------------------

# Hosts that are this machine or a service of the bundled compose stack: TLS is not needed there.
BUNDLED_HOSTS = frozenset({"localhost", "postgres", "pgbouncer"})


def is_local_host(host: str | None) -> bool:
    """A Unix socket, loopback, or a bundled service name."""
    if host is None or host.startswith("/") or host in BUNDLED_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def tls(
    address: DatabaseAddress, in_use: bool | None, pooler: str, defaults: Mapping[str, str] | None = None
) -> Result:
    """TLS to the database: required (``verify-full``) for anything but a local or bundled host.
    ``defaults``: libpq's environment (PGSSLMODE, ...), used where the URL sets nothing."""
    name = "db_tls"
    state = {True: "in use", False: "not in use", None: "unknown"}[in_use]
    behind = "; behind a pooler this is the link to the pooler" if pooler != "none" else ""
    if is_local_host(address.host):
        return passed(name, f"a local or bundled database host: TLS {state}{behind}")
    defaults = defaults or {}
    mode = address.param("sslmode") or defaults.get("sslmode") or "prefer"
    if mode == "verify-full":
        key = address.param("sslkey") or defaults.get("sslkey")
        return _client_key(key) or passed(name, f"sslmode=verify-full: TLS {state}{behind}")
    if mode == "verify-ca":
        return warned(name, "sslmode=verify-ca checks the certificate's authority, not the host name: use verify-full")
    if mode == "disable":
        return warned(name, "sslmode=disable to a remote database: only on a private link that is encrypted already")
    return warned(name, f"sslmode={mode} to a remote database: set sslmode=verify-full (and sslrootcert) in the URL")


def _client_key(key: str | None) -> Result | None:
    if key is None:
        return None
    try:
        mode = Path(key).stat().st_mode
    except OSError:
        return failed("db_tls", "the client key (sslkey) cannot be read")
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        return warned("db_tls", "the client key (sslkey) is readable by others than its owner: chmod 0600")
    return None


def ssl_in_use(conn: Connection) -> bool | None:
    """Whether this connection uses TLS, from the driver (the client's side)."""
    dbapi = getattr(conn.connection, "dbapi_connection", None)
    pgconn = getattr(dbapi, "pgconn", None)
    return None if pgconn is None else bool(pgconn.ssl_in_use)


def backend_pids(engine: Engine, rounds: int = 3) -> tuple[list[int], list[int]]:
    """The server process ids one client sees in short transactions while a second client
    takes a server connection in between (``(first client's, second client's)``). On one
    client connection they change only behind a transaction pooler: the second client gets
    the server connection the first one just gave back."""
    pid = text("SELECT pg_backend_pid()")
    first: list[int] = []
    second: list[int] = []
    with engine.connect() as a, engine.connect() as b:
        for _ in range(rounds):
            with a.begin():
                first.append(a.execute(pid).scalar_one())
            with b.begin():
                second.append(b.execute(pid).scalar_one())
                with a.begin():
                    first.append(a.execute(pid).scalar_one())
    return first, second


def ports(conn: Connection) -> tuple[int | None, int]:
    """The server's port as this connection reached it (null over a socket), and the port
    PostgreSQL listens on."""
    row = conn.execute(text("SELECT inet_server_port(), current_setting('port')::int")).one()
    return row[0], row[1]


def pooler(declared: str, first: list[int], url_port: int | None, server_port: int | None) -> Result:
    """``DATABASE_POOLER`` against what the connection shows."""
    name = "db_pooler"
    transaction_pooling = len(set(first)) > 1
    if transaction_pooling:
        if declared != "transaction":
            return failed(name, "transaction pooling detected: set DATABASE_POOLER=transaction")
        return passed(name, "DATABASE_POOLER=transaction: transaction pooling detected")
    if declared == "transaction":
        return warned(name, "DATABASE_POOLER=transaction, but the connection kept its server process")
    intermediary = url_port is not None and server_port is not None and url_port != server_port
    if intermediary and declared == "none":
        return warned(
            name,
            f"the URL names port {url_port}, the server listens on {server_port}: if a pooler sits in "
            "between, set DATABASE_POOLER (a port mapping also shows this)",
        )
    if declared == "session":
        return passed(name, "DATABASE_POOLER=session: no transaction pooling")
    return passed(name, f"DATABASE_POOLER={declared}: no evidence of a pooler")


def queue_listen(listens: bool, delivered: bool | None, poll_secs: float) -> Result:
    name = "queue_listen"
    if not listens:
        return passed(name, f"polling for new jobs every {poll_secs:g}s (no LISTEN)")
    if not delivered:
        return failed(name, "a notification did not arrive: LISTEN does not work here; set DATABASE_POOLER=transaction")
    return passed(name, "LISTEN receives notifications")


@dataclass(frozen=True)
class ServerConnections:
    max_connections: int
    reserved: int  # superuser_reserved_connections + reserved_connections
    in_use: int
    role_limit: int  # the role's rolconnlimit; -1: none


def server_connections(conn: Connection) -> ServerConnections:
    row = conn.execute(
        text(
            "SELECT current_setting('max_connections')::int, "
            "current_setting('superuser_reserved_connections')::int "
            "+ coalesce(current_setting('reserved_connections', true)::int, 0), "
            "(SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'), "
            "(SELECT rolconnlimit FROM pg_roles WHERE rolname = current_user)"
        )
    ).one()
    return ServerConnections(int(row[0]), int(row[1]), int(row[2]), int(row[3]))


def connections(need: int, server: ServerConnections, pooler: str) -> Result:
    """This process's most connections (pool size + overflow, + 1 listener) against the server."""
    name = "db_connections"
    free = server.max_connections - server.reserved - server.in_use
    behind = (
        " (behind a pooler: the server's numbers; size the pooler's pools for the peaks)" if pooler != "none" else ""
    )
    if server.role_limit >= 0 and need > server.role_limit:
        return warned(name, f"this process may open {need} connections, its role allows {server.role_limit}{behind}")
    if need > free:
        return warned(
            name,
            f"this process may open {need} connections, the server has {free} free of "
            f"{server.max_connections}{behind}: lower the pool's overflow or raise max_connections",
        )
    return passed(name, f"up to {need} connections; {free} of {server.max_connections} free on the server{behind}")


def migration_path(
    configured: bool, migrate_on_start: bool, pooler: str, first: list[int] | None, owns: bool | None
) -> Result:
    """Where migrations run: ``MIGRATION_DATABASE_URL`` should be direct and the owner's."""
    name = "db_migration_path"
    if not configured:
        if migrate_on_start and pooler == "transaction":
            return warned(
                name, "migrations run through the transaction pooler: set MIGRATION_DATABASE_URL to a direct connection"
            )
        return passed(name, "migrations use DATABASE_URL")
    if first is not None and len(set(first)) > 1:
        return failed(name, "MIGRATION_DATABASE_URL goes through a transaction pooler: point it at PostgreSQL")
    if migrate_on_start and owns is False:
        return failed(name, "MIGRATE_ON_START=true, but the role does not own the schema over MIGRATION_DATABASE_URL")
    return passed(name, "MIGRATION_DATABASE_URL is a direct connection")


def leases(rows: list[Any], now: datetime) -> Result:
    """The run leases (housekeeper): who holds each, until when."""
    if not rows:
        return passed("service_leases", "no run has taken a lease yet")
    parts = [
        f"{row.name}: {row.holder} until {row.expires_at:%Y-%m-%d %H:%M:%S}Z"
        if row.expires_at > now
        else f"{row.name}: free"
        for row in rows
    ]
    return passed("service_leases", "; ".join(parts))


def role_timeouts(idle_in_transaction_ms: int) -> Result:
    name = "db_role_timeouts"
    if idle_in_transaction_ms <= 0:
        return warned(
            name,
            "idle_in_transaction_session_timeout is 0 for this role: ALTER ROLE ... SET "
            "idle_in_transaction_session_timeout = '60s' (never options= in the URL behind a pooler)",
        )
    return passed(name, f"idle_in_transaction_session_timeout = {idle_in_transaction_ms} ms")


def idle_in_transaction_ms(conn: Connection) -> int:
    value = conn.execute(
        text("SELECT setting::int FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout'")
    )
    return int(value.scalar_one())


def now(conn: Connection) -> datetime:
    """The database's clock (UTC)."""
    from datetime import UTC

    value = conn.execute(text("SELECT now()")).scalar_one()
    return value.astimezone(UTC)
