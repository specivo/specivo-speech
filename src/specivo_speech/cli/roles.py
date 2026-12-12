"""``specivo-speech roles``: the database roles of the processes (added in 0.3.0).

    specivo-speech roles list                 # each role: exists? rights as the matrix says?
    specivo-speech roles sql                  # the SQL, for a DBA with psql (no passwords)
    specivo-speech roles grant                # grant the matrix to the roles that exist
    specivo-speech roles grant --create       # and create the missing ones
    specivo-speech roles grant --rotate       # and set new passwords of existing ones
    specivo-speech roles grant --create --pgbouncer-userlist FILE
                                              # and write PgBouncer's auth_file
    specivo-speech roles sql --pgbouncer-auth-query
                                              # SQL for PgBouncer's auth_query instead

Run as the schema owner (the role that runs ``migrate``). ``--create`` needs CREATEROLE
(or a superuser). Passwords come from ``SPEECH_DB_PASSWORD_<ROLE>`` or
``SPEECH_DB_PASSWORD_<ROLE>_FILE`` (``API``, ``WORKER``, ``MEDIA``, ``REALTIME``,
``HOUSEKEEPER``); only on a terminal, a role without one gets a random password, printed
once. The password is turned into a SCRAM verifier on this side: the server and its
statement log never see it. ``migrate`` grants again after every upgrade, so this is
needed once, and again only to create, rotate or check.

PgBouncer in front of the database authenticates each role itself. ``--pgbouncer-userlist
FILE`` sets every role's password (each needs its variable, as above; a random one only for
a role being created) and writes the same SCRAM verifiers to FILE (``"role"
"SCRAM-SHA-256$..."`` lines, mode 0600, replaced atomically; lines of other users stay),
PgBouncer's ``auth_file``: PgBouncer checks the client against it and logs in to the server
with SCRAM pass-through, so it never holds a password. A verifier already in FILE that
matches the password is set again unchanged, so a running PgBouncer keeps working; after
any change, PgBouncer needs a reload (SIGHUP; the compose overlays send it by themselves
within 5 s). The alternative, ``roles sql
--pgbouncer-auth-query``, prints a lookup function for PgBouncer's ``auth_query`` that a
superuser runs once.

Run as the schema owner over ``MIGRATION_DATABASE_URL`` (else ``DATABASE_URL``): the
owner is never a PgBouncer user.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable
    from types import ModuleType


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="specivo-speech roles",
        description="Database roles per process (run as the schema owner). "
        "Settings: DB_ROLE_PREFIX, DATABASE_*, MIGRATION_DATABASE_URL.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="each role: whether it exists and whether its rights match")
    q = sub.add_parser("sql", help="print the SQL that creates the roles and grants their rights (no passwords)")
    q.add_argument(
        "--pgbouncer-auth-query",
        action="store_true",
        help="print instead the lookup function for PgBouncer's auth_query (for a superuser)",
    )
    p = sub.add_parser("grant", help="grant every existing role exactly its rights")
    p.add_argument("--create", action="store_true", help="create the roles that do not exist")
    p.add_argument("--rotate", action="store_true", help="set new passwords for roles that exist")
    p.add_argument(
        "--pgbouncer-userlist",
        metavar="FILE",
        type=Path,
        help="set every role's password and write their SCRAM verifiers to FILE (PgBouncer's auth_file)",
    )
    return ap


def _matrix() -> ModuleType:
    from specivo_speech.store import roles

    return roles


def _prefix() -> str:
    from specivo_speech.core.settings_security import RoleSettings

    return RoleSettings().db_role_prefix


def _sql(prefix: str) -> int:
    role_matrix = _matrix()
    from sqlalchemy.dialects import postgresql

    quote = postgresql.dialect().identifier_preparer.quote
    names = role_matrix.role_names(prefix)
    print("-- As a role with CREATEROLE; then give each a password with psql's \\password ROLE")
    print("-- (it sends a SCRAM verifier, never the password).")
    for name in names.values():
        print(f"CREATE ROLE {quote(name)} WITH {role_matrix.ROLE_ATTRIBUTES};")
    print("-- As the schema owner, in the speech database:")
    print("BEGIN;")
    for role, name in names.items():
        for statement in role_matrix.grant_statements(role, name, quote):
            print(statement + ";")
    print("-- As the database's owner:")
    for statement in role_matrix.database_statements("<database>", names.values(), quote):
        print(statement + ";")
    print("COMMIT;")
    return 0


def _sql_auth_query(prefix: str) -> int:
    role_matrix = _matrix()
    from sqlalchemy.dialects import postgresql

    quote = postgresql.dialect().identifier_preparer.quote
    lookup = role_matrix.role_name(prefix, role_matrix.PGBOUNCER_ROLE)
    print("-- PgBouncer's auth_query: as a superuser, in the speech database (pg_authid needs one).")
    print(f"-- Then give {lookup} a password with psql's \\password {lookup}, and in pgbouncer.ini:")
    print(f"--   auth_user = {lookup}")
    function = f"{role_matrix.PGBOUNCER_SCHEMA}.{role_matrix.PGBOUNCER_FUNCTION}"
    print(f"--   auth_query = SELECT usename, passwd FROM {function}($1)")
    print(f'--   auth_file holds one line for it: "{lookup}" "<its SCRAM verifier>"')
    print("BEGIN;")
    for statement in role_matrix.pgbouncer_auth_query_statements(prefix, quote):
        print(statement + ";")
    print(f"GRANT CONNECT ON DATABASE <database> TO {quote(lookup)};")
    print("COMMIT;")
    return 0


def _passwords(args: argparse.Namespace, missing: set[str], prefix: str) -> tuple[dict[str, str], list[str]]:
    """The passwords to set: given ones for the roles being created (``--create``) or
    rotated (``--rotate``), and for every role with ``--pgbouncer-userlist``; random ones
    only on a terminal. The roles printed."""
    role_matrix = _matrix()
    from specivo_speech.core.settings_security import RoleSettings

    settings = RoleSettings()
    chosen: dict[str, str] = {}
    printed: list[str] = []
    for role, name in role_matrix.role_names(prefix).items():
        present = name not in missing
        creating = args.create and not present
        userlist = args.pgbouncer_userlist is not None and present
        if not (creating or (args.rotate and present) or userlist):
            continue
        password = settings.role_password(role)
        if password is None:
            password = _random_password(role, name, creating)
            printed.append(role)
        chosen[role] = password
    return chosen, printed


def _random_password(role: str, name: str, creating: bool) -> str:
    """A random password for a role being created, only on a terminal (printed once): an
    existing role's password is never replaced by one nobody asked for."""
    if creating and sys.stdin.isatty() and sys.stdout.isatty():
        return secrets.token_urlsafe(32)
    raise ValueError(
        f"no password for {name}: set SPEECH_DB_PASSWORD_{role.upper()} (or _FILE)"
        + ("; a random one is made only on a terminal" if creating else "")
    )


def _grant(conn: Any, args: argparse.Namespace, prefix: str, shown: list[str], verifiers: dict[str, str]) -> int:
    """Grant; the random passwords go to ``shown``, printed once the transaction commits,
    and with ``--pgbouncer-userlist`` the verifiers set to ``verifiers``, written then."""
    role_matrix = _matrix()
    from specivo_speech.store.repos import audit

    names = role_matrix.role_names(prefix)
    missing = set(names.values()) - role_matrix.existing_roles(conn, names.values())
    passwords, printed = _passwords(args, missing, prefix)
    reuse = _read_userlist(args.pgbouncer_userlist) if args.pgbouncer_userlist is not None else {}
    report = role_matrix.apply(conn, prefix, passwords=passwords, create=args.create, reuse=reuse)
    if args.pgbouncer_userlist is not None:
        verifiers.update(report.verifiers)
    audit.record(
        conn,
        audit.AuditEntry(
            audit.Action.ROLES_GRANTED,
            "cli",
            details={"roles": report.granted, "created": report.created, "passwords_set": report.passwords_set},
        ),
    )
    for name in report.created:
        print(f"created {name}")
    for name in report.passwords_set:
        print(f"new password for {name}")
    for name in report.granted:
        print(f"granted {name}")
    for name in report.missing:
        print(f"missing {name} (create it with --create)", file=sys.stderr)
    if not report.database_restricted and report.granted:
        print("note: not the database's owner: PUBLIC keeps CONNECT and TEMPORARY (see `roles sql`)", file=sys.stderr)
    shown += [f"{names[role]} password (shown once): {passwords[role]}" for role in printed]
    return 0


def _read_userlist(path: Path) -> dict[str, str]:
    """The verifiers in an existing auth_file (none when it does not exist yet)."""
    try:
        return _matrix().parse_userlist(path.read_text())
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc.strerror}") from None


def write_userlist(path: Path, verifiers: dict[str, str], ours: Iterable[str] = ()) -> None:
    """Write ``verifiers`` into the auth_file ``path`` (mode 0600, replaced atomically). Lines
    of roles that are not this deployment's (``ours``) stay as they are."""
    try:
        existing = path.read_text()
    except FileNotFoundError:
        existing = ""
    content = _matrix().merge_userlist(existing, verifiers, ours)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _list(conn: Any, prefix: str) -> int:
    role_matrix = _matrix()
    names = role_matrix.role_names(prefix)
    present = role_matrix.existing_roles(conn, names.values())
    status = 0
    for role, name in names.items():
        if name not in present:
            print(f"{name:24} missing")
            continue
        found = role_matrix.drift(conn, role, name)
        if not found.lacking and not found.extra and not found.escalation:
            print(f"{name:24} ok")
            continue
        status = 1
        beyond = ", ".join(found.escalation + found.extra) or "-"
        print(f"{name:24} differs: lacks {', '.join(found.lacking) or '-'}; beyond: {beyond}")
    return status


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        prefix = _prefix()
        if args.cmd == "sql":
            return _sql_auth_query(prefix) if args.pgbouncer_auth_query else _sql(prefix)
        from specivo_speech.core.settings import load_database_settings

        load_database_settings().require_database_password()
        from specivo_speech.store.engine import begin, configure, make_migration_engine

        configure(sync=make_migration_engine())  # the schema owner's command: the migration path

        shown: list[str] = []
        verifiers: dict[str, str] = {}
        with begin() as conn:
            if args.cmd == "list":
                return _list(conn, prefix)
            code = _grant(conn, args, prefix, shown, verifiers)
        if args.pgbouncer_userlist is not None:
            ours = _matrix().role_names(prefix).values()
            write_userlist(args.pgbouncer_userlist, verifiers, ours)
            print(f"wrote {len(verifiers)} roles to the PgBouncer auth_file (PgBouncer applies it on reload: SIGHUP)")
        for line in shown:
            print(line)
        return code
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
