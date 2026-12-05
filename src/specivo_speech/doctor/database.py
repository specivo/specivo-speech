"""Checks of the database connection: reachable, schema current, the role's rights."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import Connection, text

from specivo_speech.doctor import Result, failed, passed, skipped, warned

if TYPE_CHECKING:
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
