"""``specivo-speech audit``: the audit log (added in 0.3.0).

    specivo-speech audit list [--tenant NAME|ID] [--action ACTION] [--since T] [--limit 50] [--json]
    specivo-speech audit retention            # how long rows are kept
    specivo-speech audit retention 730        # keep 730 days (0: for ever; else 30 to 36500)

Run as the schema owner (the role that runs ``migrate``). Rows are newest first. A row
holds ids, counts and setting names, never content. The housekeeper deletes rows past the
retention (365 days by default), at most 30 days younger; nothing else deletes them.
Reading through ``GET /v1/admin/audit-log`` (an ``operator`` key) is recorded as
``audit_log.read``; reading here is not (the owner can read the table anyway).
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import asdict
from datetime import datetime
from typing import Any


def _aware(value: str) -> datetime:
    """An ISO time with its UTC offset (``Z`` or ``+07:00``)."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO time: {value!r}") from exc
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{value!r} has no UTC offset: add Z or +HH:MM")
    return moment


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="specivo-speech audit", description="The audit log (run as the schema owner). Settings: DATABASE_*."
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list", help="rows, newest first")
    p.add_argument("--tenant", help="only rows about this tenant: its name, or its id (a purged tenant has no name)")
    p.add_argument("--action", help="e.g. key.created")
    p.add_argument("--since", type=_aware, help="ISO time, e.g. 2026-12-01T00:00:00+00:00")
    p.add_argument("--until", type=_aware, help="ISO time")
    p.add_argument("--limit", type=int, default=50, help="at most this many rows (default 50, at most 1000)")
    p.add_argument("--json", action="store_true", help="one JSON object per line")
    p = sub.add_parser("retention", help="show or set how many days rows are kept")
    p.add_argument("days", nargs="?", type=int, help="0 keeps every row; else 30 to 36500")
    return ap


def _line(row: Any) -> str:
    target = f"{row.target_kind}:{row.target_id}" if row.target_kind else "-"
    actor = f"key:{row.actor_key_id}" if row.actor_key_id else row.actor_kind
    details = json.dumps(row.details, sort_keys=True, separators=(",", ":"))
    return (
        f"{row.id:>8} {row.at.isoformat(timespec='seconds')} {row.action:32} {actor:42} "
        f"tenant={row.tenant_id or '-'} target={target} ip={row.ip or '-'} role={row.db_role} {details}"
    )


def _tenant_id(conn: Any, given: str) -> uuid.UUID | None:
    """The tenant ``given`` means: the one with this id, else the one with this name (a name may
    look like another tenant's id), else the id itself."""
    from specivo_speech.store.repos import tenants

    try:
        tenant_id = uuid.UUID(given)
    except ValueError:
        tenant_id = None
    if tenant_id is not None and tenants.get(conn, tenant_id) is not None:
        return tenant_id
    row = tenants.get_by_name(conn, given)
    return row.id if row is not None else tenant_id


def _list(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import audit

    if not 1 <= args.limit <= 1000:
        print("error: --limit is 1 to 1000", file=sys.stderr)
        return 2
    tenant_id = None
    if args.tenant is not None and (tenant_id := _tenant_id(conn, args.tenant)) is None:
        print(f"error: no tenant named {args.tenant!r} (a purged tenant is found by its id)", file=sys.stderr)
        return 1
    where = audit.AuditFilter(tenant_id=tenant_id, action=args.action, since=args.since, until=args.until)
    for row in audit.page(conn, where, args.limit):
        if args.json:
            print(json.dumps(asdict(row), default=str, sort_keys=True))
        else:
            print(_line(row))
    return 0


def _retention(conn: Any, days: int | None) -> int:
    from specivo_speech.store.repos import audit

    if days is None:
        current = audit.retention_days(conn)
        if current is None:
            print("error: the audit settings row is missing: run `specivo-speech migrate`", file=sys.stderr)
            return 1
        print("audit rows kept for ever" if current == 0 else f"audit rows kept {current} days")
        return 0
    try:
        audit.set_retention(conn, days)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except LookupError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 1
    audit.record(conn, audit.AuditEntry(audit.Action.AUDIT_RETENTION_CHANGED, "cli", details={"retention_days": days}))
    print("audit rows kept for ever" if days == 0 else f"audit rows kept {days} days")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    from specivo_speech.core.settings import load_database_settings

    load_database_settings().require_database_password()
    from specivo_speech.store.engine import begin

    with begin() as conn:
        if args.cmd == "list":
            return _list(conn, args)
        return _retention(conn, args.days)
