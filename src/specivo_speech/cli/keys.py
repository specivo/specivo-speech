"""``specivo-speech tenants`` and ``specivo-speech keys``: manage tenants and their API keys.

    specivo-speech tenants create NAME [--default-language th]
    specivo-speech tenants list
    specivo-speech tenants suspend NAME      # keys stop working, queued jobs wait
    specivo-speech tenants activate NAME
    specivo-speech tenants set NAME --max-priority 7   # quotas; "default" removes one
    specivo-speech tenants set NAME --transcript-days 90 --source-hours 72   # retention
    specivo-speech tenants purge NAME --yes  # delete every file, job, key of a tenant

    specivo-speech keys create --tenant NAME --name LABEL --scopes recognize [--create-tenant]
    specivo-speech keys create --tenant ops --name status --operator [--create-tenant]
    specivo-speech keys list [--tenant NAME]
    specivo-speech keys revoke PREFIX [--tenant NAME]

Retention (added in 0.2.0): ``--source-hours``, ``--output-days``, ``--transcript-days`` and
``--job-days`` set the tenant's own periods, each at most the deployment's cap
(``RETENTION_*_MAX_*``); 0 keeps until deleted (only where the cap is 0); "default"
removes the tenant's value. ``purge`` marks the tenant ``deleting``: its keys stop at
once, and the housekeeper deletes its data and blobs, then leaves a scrubbed tombstone.

``--operator`` makes a key of the deployment's operator (``GET /v1/admin/status``: every
tenant's open jobs by pool, the live workers, database and blob store health). Give it to
whoever runs the service, never to a tenant; keep it in a tenant of its own.

A key is printed once, at creation; the database keeps only its hash. Several keys per
tenant allow rotation: create a new one, move the caller over, revoke the old one.
Arguments are parsed before anything that needs the server extra is imported, so
``--help`` works on the base install. Connection settings: POSTGRES_*.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from specivo_speech.core import keys as keygen
from specivo_speech.core import quotas
from specivo_speech.core.retention import KINDS

_STORE_HINT = "Store this key now; it is not shown again."


def tenants_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specivo-speech tenants", description="Manage tenants.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create", help="create a tenant")
    p.add_argument("name")
    p.add_argument("--default-language", default=None, help="language code used when a job names none")
    sub.add_parser("list", help="list tenants")
    p = sub.add_parser("set", help="set a tenant's quotas and retention")
    p.add_argument("name")
    p.add_argument(
        "--max-priority",
        default=None,
        help=f"highest job priority the tenant may ask for, 0 to 9, or 'default' ({quotas.DEFAULT_MAX_PRIORITY})",
    )
    for kind in KINDS:
        p.add_argument(
            f"--{kind.replace('_', '-')}",
            dest=kind,
            default=None,
            help=f"retention: {kind.replace('_', ' ')}, up to the deployment's cap; 0: keep; or 'default'",
        )
    p = sub.add_parser("purge", help="delete every file, transcript, job and key of a tenant (the housekeeper does it)")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true", required=True, help="confirm: this cannot be undone")
    for cmd, text in (
        ("suspend", "stop every key of a tenant; its queued jobs wait (not claimed) until it is activated"),
        ("activate", "let a suspended tenant's keys work and its queued jobs run"),
    ):
        p = sub.add_parser(cmd, help=text)
        p.add_argument("name")
    return ap


def keys_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specivo-speech keys", description="Manage the API keys of tenants.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create", help="create a key for a tenant (printed once)")
    p.add_argument("--tenant", required=True, help="the tenant's name")
    p.add_argument("--name", required=True, help="a label for the key, unique within the tenant")
    p.add_argument("--scopes", default=None, help=f"comma list of {', '.join(keygen.SCOPES)}")
    p.add_argument(
        "--operator",
        action="store_true",
        help="the deployment operator's scope (GET /v1/admin/status over all tenants); never for a tenant's own key",
    )
    p.add_argument("--expires-in-days", type=int, default=None, help="the key stops working after this many days")
    p.add_argument("--create-tenant", action="store_true", help="create the tenant when it does not exist")
    p = sub.add_parser("list", help="list keys (never the keys themselves)")
    p.add_argument("--tenant", default=None)
    p = sub.add_parser("revoke", help="revoke one key by its prefix")
    p.add_argument("prefix")
    p.add_argument("--tenant", default=None, help="refuse unless the key belongs to this tenant")
    return ap


def _connect() -> Any:
    from specivo_speech.core.settings import load_database_settings

    load_database_settings().require_database_password()
    from specivo_speech.store.engine import begin

    return begin()


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def tenants_main(argv: list[str] | None = None) -> int:
    args = tenants_parser().parse_args(argv)
    from specivo_speech.store.repos import tenants

    with _connect() as conn:
        if args.cmd == "create":
            if tenants.get_by_name(conn, args.name) is not None:
                return _fail(f"a tenant named {args.name!r} exists")
            row = tenants.create(conn, name=args.name, default_language=args.default_language)
            print(row.id)
        elif args.cmd == "list":
            for row in tenants.list_all(conn):
                print(f"{row.name:24} {row.status:10} max_priority={quotas.max_priority(row.quotas)} {row.id}")
        elif args.cmd == "set":
            return _set(conn, args)
        elif args.cmd == "purge":
            return _purge(conn, args)
        else:
            row = tenants.get_by_name(conn, args.name)
            if row is None:
                return _fail(f"no tenant named {args.name!r}")
            tenants.set_status(conn, row.id, "active" if args.cmd == "activate" else "suspended")
    return 0


def _set(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    given = {kind: getattr(args, kind) for kind in KINDS if getattr(args, kind) is not None}
    if args.max_priority is None and not given:
        return _fail("give --max-priority or a retention period (--transcript-days, ...)")
    try:
        retention = _retention_values(given)
    except ValueError as exc:
        return _fail(str(exc))
    raw = (args.max_priority or "").strip().lower()
    if args.max_priority is not None and raw != "default" and not (raw.isdigit() and int(raw) in quotas.PRIORITY_RANGE):
        return _fail("--max-priority must be 0 to 9 or 'default'")
    row = tenants.get_by_name(conn, args.name)
    if row is None:
        return _fail(f"no tenant named {args.name!r}")
    if args.max_priority is not None:
        tenants.set_quota(conn, row.id, quotas.MAX_PRIORITY, None if raw == "default" else int(raw))
    for kind, value in retention.items():
        tenants.set_retention(conn, row.id, kind, value)
    return 0


def _retention_values(given: dict[str, str]) -> dict[str, int | None]:
    """The retention flags as values to store (None: back to the default), each checked
    against the deployment's cap (``RetentionTooLong``, a ``ValueError``)."""
    from specivo_speech.core.retention import tenant_setting
    from specivo_speech.core.settings import RetentionSettings

    limits = RetentionSettings().retention_limits()
    values: dict[str, int | None] = {}
    for kind, raw in given.items():
        text = raw.strip().lower()
        if text == "default":
            values[kind] = None
        elif text.isdigit():
            values[kind] = tenant_setting(limits, kind, int(text))
        else:
            raise ValueError(f"--{kind.replace('_', '-')} must be a whole number or 'default'")
    return values


def _purge(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    row = tenants.get_by_name(conn, args.name)
    if row is None:
        return _fail(f"no tenant named {args.name!r}")
    if not tenants.mark_deleting(conn, row.id):
        return _fail(f"tenant {args.name!r} is being purged already")
    print(f"tenant {args.name} ({row.id}) marked for purge; the housekeeper deletes its data")
    return 0


def _create_key(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.store.repos import keys, tenants

    if args.scopes is None and not args.operator:
        return _fail("give --scopes, --operator or both")
    scopes = keygen.parse_scopes(args.scopes) if args.scopes is not None else []
    if args.operator:
        scopes.append(keygen.OPERATOR)
    tenant = tenants.get_by_name(conn, args.tenant)
    if tenant is None and args.create_tenant:
        tenant = tenants.create(conn, name=args.tenant)
    if tenant is None:
        return _fail(f"no tenant named {args.tenant!r}; create it with `specivo-speech tenants create {args.tenant}`")
    context = TenantContext(tenant.id)
    if any(k.name == args.name for k in keys.list_for_tenant(conn, context)):
        return _fail(f"tenant {args.tenant!r} has a key named {args.name!r}; pick another name")
    expires = None
    if args.expires_in_days is not None:
        expires = datetime.now(UTC) + timedelta(days=args.expires_in_days)
    _, key = keys.create(conn, context, name=args.name, scopes=scopes, expires_at=expires)
    print(key)
    print(_STORE_HINT, file=sys.stderr)
    return 0


def _state(revoked: Any, expires: Any) -> str:
    if revoked:
        return "revoked"
    if expires is not None and expires <= datetime.now(UTC):
        return "expired"
    return "active"


def _revoke(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import keys

    owner = keys.owner_of_prefix(conn, args.prefix)
    if owner is None:
        return _fail(f"no active key with prefix {args.prefix!r}")
    if args.tenant is not None and owner != args.tenant:
        return _fail(f"key {args.prefix!r} belongs to tenant {owner!r}, not {args.tenant!r}; nothing revoked")
    keys.revoke_by_prefix(conn, args.prefix)
    print(f"revoked {args.prefix} of tenant {owner}")
    return 0


def keys_main(argv: list[str] | None = None) -> int:
    args = keys_parser().parse_args(argv)
    from specivo_speech.store.repos import keys

    try:
        with _connect() as conn:
            if args.cmd == "create":
                return _create_key(conn, args)
            if args.cmd == "list":
                for k in keys.list_all(conn, args.tenant):
                    used = f"{k.last_used_at:%Y-%m-%d %H:%M}" if k.last_used_at else "-"
                    print(
                        f"{k.tenant_name:20} {k.name:20} {','.join(k.scopes):24} {k.prefix:14} "
                        f"{_state(k.revoked_at, k.expires_at):8} created={k.created_at:%Y-%m-%d} last_used={used}"
                    )
                return 0
            return _revoke(conn, args)
    except ValueError as exc:
        return _fail(str(exc))
