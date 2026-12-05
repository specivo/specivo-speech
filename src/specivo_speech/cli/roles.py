"""``specivo-speech roles``: the database roles of the processes (added in 0.3.0).

    specivo-speech roles list                 # each role: exists? rights as the matrix says?
    specivo-speech roles sql                  # the SQL, for a DBA with psql (no passwords)
    specivo-speech roles grant                # grant the matrix to the roles that exist
    specivo-speech roles grant --create       # and create the missing ones
    specivo-speech roles grant --rotate       # and set new passwords of existing ones

Run as the schema owner (the role that runs ``migrate``). ``--create`` needs CREATEROLE
(or a superuser). Passwords come from ``SPEECH_DB_PASSWORD_<ROLE>`` or
``SPEECH_DB_PASSWORD_<ROLE>_FILE`` (``API``, ``WORKER``, ``MEDIA``, ``REALTIME``,
``HOUSEKEEPER``); only on a terminal, a role without one gets a random password, printed
once. The password is turned into a SCRAM verifier on this side: the server and its
statement log never see it. ``migrate`` grants again after every upgrade, so this is
needed once, and again only to create, rotate or check.
"""

from __future__ import annotations

import argparse
import secrets
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from types import ModuleType


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="specivo-speech roles",
        description="Database roles per process (run as the schema owner). Settings: DB_ROLE_PREFIX, POSTGRES_*.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="each role: whether it exists and whether its rights match")
    sub.add_parser("sql", help="print the SQL that creates the roles and grants their rights (no passwords)")
    p = sub.add_parser("grant", help="grant every existing role exactly its rights")
    p.add_argument("--create", action="store_true", help="create the roles that do not exist")
    p.add_argument("--rotate", action="store_true", help="set new passwords for roles that exist")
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


def _passwords(args: argparse.Namespace, missing: set[str], prefix: str) -> tuple[dict[str, str], list[str]]:
    """The passwords to set: given ones for the roles being created (``--create``) or
    rotated (``--rotate``); random ones only on a terminal. The roles printed."""
    role_matrix = _matrix()
    from specivo_speech.core.settings_security import RoleSettings

    settings = RoleSettings()
    chosen: dict[str, str] = {}
    printed: list[str] = []
    for role, name in role_matrix.role_names(prefix).items():
        wanted = (args.create and name in missing) or (args.rotate and name not in missing)
        if not wanted:
            continue
        password = settings.role_password(role)
        if password is None and sys.stdin.isatty() and sys.stdout.isatty():
            password = secrets.token_urlsafe(32)
            printed.append(role)
        if password is None:
            raise ValueError(
                f"no password for {name}: set SPEECH_DB_PASSWORD_{role.upper()} (or _FILE); "
                "a random one is made only on a terminal"
            )
        chosen[role] = password
    return chosen, printed


def _grant(conn: Any, args: argparse.Namespace, prefix: str, shown: list[str]) -> int:
    """Grant; the random passwords go to ``shown``, printed once the transaction commits."""
    role_matrix = _matrix()
    from specivo_speech.store.repos import audit

    names = role_matrix.role_names(prefix)
    missing = set(names.values()) - role_matrix.existing_roles(conn, names.values())
    passwords, printed = _passwords(args, missing, prefix)
    report = role_matrix.apply(conn, prefix, passwords=passwords, create=args.create)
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
            return _sql(prefix)
        from specivo_speech.core.settings import load_database_settings

        load_database_settings().require_database_password()
        from specivo_speech.store.engine import begin

        shown: list[str] = []
        with begin() as conn:
            if args.cmd == "list":
                return _list(conn, prefix)
            code = _grant(conn, args, prefix, shown)
        for line in shown:
            print(line)
        return code
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
