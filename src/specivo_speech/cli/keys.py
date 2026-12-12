"""``specivo-speech tenants`` and ``specivo-speech keys``: manage tenants and their API keys.

    specivo-speech tenants create NAME [--default-language th]
    specivo-speech tenants list
    specivo-speech tenants suspend NAME      # keys stop working, queued jobs wait
    specivo-speech tenants activate NAME
    specivo-speech tenants set NAME --max-priority 7   # quotas; "default" removes one
    specivo-speech tenants set NAME --quota max_queued_jobs=200 --quota storage_gb=default
    specivo-speech tenants quotas NAME       # the tenant's own quotas
    specivo-speech tenants usage NAME [--from 2026-12-01] [--to 2027-01-01] [--group-by day,kind]
    specivo-speech tenants set NAME --transcript-days 90 --source-hours 72   # retention
    specivo-speech tenants set NAME --egress-allow 10.20.0.0/24   # webhooks: "none", "default"
    specivo-speech tenants set NAME --url-fetch-prefixes https://media.example.com/in/   # "none", "default"
    specivo-speech tenants purge NAME --yes  # delete every file, job, key of a tenant

    specivo-speech keys create --tenant NAME --name LABEL --scopes recognize [--create-tenant]
    specivo-speech keys create --tenant ops --name status --operator [--create-tenant]
    specivo-speech keys list [--tenant NAME]
    specivo-speech keys revoke PREFIX [--tenant NAME]
    specivo-speech keys limit PREFIX --requests-per-minute 120   # or "none"
    specivo-speech keys create ... --allow-remote   # remote engines: `specivo-speech remote --help`

Quotas (added in 0.3.0, ``core.quotas``): a tenant's own value wins over the deployment's
default (``TENANT_*`` settings); 0 is no limit, ``default`` removes the tenant's value. A key
may carry its own requests per minute (``keys create --requests-per-minute``, ``keys limit``),
counted besides its tenant's ``requests_per_minute``.

Retention (added in 0.2.0): ``--source-hours``, ``--output-days``, ``--transcript-days`` and
``--job-days`` set the tenant's own periods, each at most the deployment's cap
(``RETENTION_*_MAX_*``); 0 keeps until deleted (only where the cap is 0); "default"
removes the tenant's value. ``purge`` marks the tenant ``deleting``: its keys stop at
once, and the housekeeper deletes its data and blobs, then leaves a scrubbed tombstone.

Egress (added in 0.3.0): ``--egress-allow`` sets the private networks the tenant's webhooks
may call: a comma list of CIDRs, each inside the deployment's ``EGRESS_ALLOW_CIDRS`` (as this
command's environment sets it); ``none``: public addresses only; ``default``: the
deployment's ``EGRESS_TENANT_DEFAULT`` (all of ``EGRESS_ALLOW_CIDRS``, or none). The
services narrow it to the deployment's allowance again at every check, so it never widens it.

Fetch by URL (added in 0.4.0): ``--url-fetch-prefixes`` sets the URL prefixes the tenant may
fetch from: a comma list, each inside one of the deployment's ``URL_FETCH_PREFIXES`` (as this
command's environment sets it); ``none``: nothing; ``default``: the deployment's
``URL_FETCH_TENANT_DEFAULT`` (all of ``URL_FETCH_PREFIXES``, or nothing). A URL must match
both lists at every check, so the tenant's list never widens the deployment's.

``--operator`` makes a key of the deployment's operator (``GET /v1/admin/status``: every
tenant's open jobs by pool, the live workers, database and blob store health). Give it to
whoever runs the service, never to a tenant; keep it in a tenant of its own.

A key is printed once, at creation; the database keeps only its hash. Several keys per
tenant allow rotation: create a new one, move the caller over, revoke the old one.
Arguments are parsed before anything that needs the server extra is imported, so
``--help`` works on the base install. Connection settings: DATABASE_*.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING, Any

from specivo_speech.core import keys as keygen
from specivo_speech.core import quotas
from specivo_speech.core.retention import KINDS

if TYPE_CHECKING:
    from specivo_speech.store.rows import KeyListing

_STORE_HINT = "Store this key now; it is not shown again."


def tenants_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specivo-speech tenants", description="Manage tenants.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create", help="create a tenant")
    p.add_argument("name")
    p.add_argument("--default-language", default=None, help="language code used when a job names none")
    sub.add_parser("list", help="list tenants")
    p = sub.add_parser("set", help="set a tenant's quotas, retention and egress allowance")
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
    p.add_argument(
        "--quota",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="a quota (repeatable): "
        + "; ".join(f"{q.name}: {q.text}" for q in quotas.QUOTAS.values())
        + ". 0: no limit; 'default': the deployment's default",
    )
    p.add_argument(
        "--egress-allow",
        default=None,
        metavar="CIDRS",
        help="private networks the tenant's webhooks may call: comma list of CIDRs inside EGRESS_ALLOW_CIDRS; "
        "'none': public addresses only; 'default': EGRESS_TENANT_DEFAULT",
    )
    p.add_argument(
        "--url-fetch-prefixes",
        default=None,
        metavar="PREFIXES",
        help="URL prefixes the tenant may fetch files from: comma list, each inside URL_FETCH_PREFIXES; "
        "'none': nothing; 'default': URL_FETCH_TENANT_DEFAULT",
    )
    p = sub.add_parser(
        "quotas", help="show a tenant's own quotas and egress allowance (unset ones have the deployment's default)"
    )
    p.add_argument("name")
    p = sub.add_parser("usage", help="sums of a tenant's usage records (UTC)")
    p.add_argument("name")
    p.add_argument("--from", dest="start", default=None, help="ISO date or time (UTC); default: this month's start")
    p.add_argument("--to", dest="end", default=None, help="ISO date or time (UTC), exclusive; default: now")
    p.add_argument("--group-by", default="kind", help="comma list of day, month, kind, model (default: kind)")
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
    p.add_argument("--requests-per-minute", type=int, default=None, help="the key's own rate limit (0 or unset: none)")
    p.add_argument("--create-tenant", action="store_true", help="create the tenant when it does not exist")
    p.add_argument(
        "--allow-remote",
        action="store_true",
        help="the key may send audio to remote engines its tenant allows (`specivo-speech remote --help`)",
    )
    p = sub.add_parser("list", help="list keys (never the keys themselves)")
    p.add_argument("--tenant", default=None)
    p = sub.add_parser("limit", help="set or remove the rate limit of one key by its prefix")
    p.add_argument("prefix")
    p.add_argument("--requests-per-minute", required=True, help="requests per minute, or 'none'")
    p = sub.add_parser("revoke", help="revoke one key by its prefix")
    p.add_argument("prefix")
    p.add_argument("--tenant", default=None, help="refuse unless the key belongs to this tenant")
    return ap


def _connect() -> Any:
    from specivo_speech.core.settings import load_database_settings

    load_database_settings().require_database_password()
    from specivo_speech.store.engine import begin

    return begin()


def _audit(
    conn: Any, action: str, tenant_id: Any = None, target: tuple[str, str] | None = None, **details: Any
) -> None:
    """An audit row for an operator's change, in the change's transaction."""
    from specivo_speech.store.repos import audit

    kind, target_id = target if target is not None else (None, None)
    entry = audit.AuditEntry(
        audit.Action(action),
        "cli",
        tenant_id=tenant_id,
        target_kind=kind,
        target_id=target_id,
        details={k: v for k, v in details.items() if v is not None},
    )
    audit.record(conn, entry)


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def tenants_main(argv: list[str] | None = None) -> int:
    args = tenants_parser().parse_args(argv)
    from specivo_speech.store.repos import tenants

    with _connect() as conn:
        if args.cmd == "create":
            return _create_tenant(conn, args)
        elif args.cmd == "list":
            for row in tenants.list_all(conn):
                print(f"{row.name:24} {row.status:10} max_priority={quotas.max_priority(row.quotas)} {row.id}")
        elif args.cmd == "set":
            return _set(conn, args)
        elif args.cmd in ("quotas", "usage"):
            return _show(conn, args)
        elif args.cmd == "purge":
            return _purge(conn, args)
        else:
            return _set_status(conn, args)
    return 0


def _create_tenant(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    if tenants.get_by_name(conn, args.name) is not None:
        return _fail(f"a tenant named {args.name!r} exists")
    row = tenants.create(conn, name=args.name, default_language=args.default_language)
    _audit(conn, "tenant.created", row.id, ("tenant", str(row.id)), default_language=args.default_language)
    print(row.id)
    return 0


def _set_status(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    row = tenants.get_by_name(conn, args.name)
    if row is None:
        return _fail(f"no tenant named {args.name!r}")
    status = "active" if args.cmd == "activate" else "suspended"
    tenants.set_status(conn, row.id, status)
    action = "tenant.activated" if status == "active" else "tenant.suspended"
    _audit(conn, action, row.id, ("tenant", str(row.id)))
    return 0


def _set(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    given = {kind: getattr(args, kind) for kind in KINDS if getattr(args, kind) is not None}
    if not (given or args.quota) and all(
        v is None for v in (args.max_priority, args.egress_allow, args.url_fetch_prefixes)
    ):
        return _fail(
            "give --quota, --max-priority, --egress-allow, --url-fetch-prefixes or a retention period "
            "(--transcript-days, ...)"
        )
    try:
        retention = _retention_values(given)
        values = _quota_values(args)
        egress = _egress_value(args.egress_allow)
        prefixes = _prefixes_value(args.url_fetch_prefixes)
    except ValueError as exc:
        return _fail(str(exc))
    row = tenants.get_by_name(conn, args.name)
    if row is None:
        return _fail(f"no tenant named {args.name!r}")
    for name, value in values.items():
        tenants.set_quota(conn, row.id, name, value)
    for kind, value in retention.items():
        tenants.set_retention(conn, row.id, kind, value)
    if egress is not _UNCHANGED:
        tenants.set_policy(conn, row.id, EGRESS_KEY, egress)
    if prefixes is not _UNCHANGED:
        tenants.set_policy(conn, row.id, URL_FETCH_KEY, prefixes)
    _audit(
        conn,
        "tenant.settings_changed",
        row.id,
        ("tenant", str(row.id)),
        quotas=values or None,
        retention=retention or None,
        egress_allow_cidrs=None if egress is _UNCHANGED else ("default" if egress is None else egress),
        url_fetch_prefixes=_shown_change(prefixes),
    )
    return 0


# ``tenants.policy`` key of the egress allowance; a test keeps it equal to
# ``net.egress.TENANT_POLICY_KEY`` (that module needs the server extra).
EGRESS_KEY = "egress_allow_cidrs"
_UNCHANGED: Any = object()


def _egress_value(text: str | None) -> Any:
    """``--egress-allow`` as the value to store: a list of CIDRs (``none``: an empty list),
    None for ``default``, ``_UNCHANGED`` when not given. ``ValueError`` for a network that
    is not a CIDR or lies outside the deployment's ``EGRESS_ALLOW_CIDRS``."""
    if text is None:
        return _UNCHANGED
    word = text.strip().lower()
    if word == "default":
        return None
    if word == "none":
        return []
    from specivo_speech.core.settings_webhooks import WebhookSettings
    from specivo_speech.net.egress import parse_networks, within_any

    try:
        networks = parse_networks([part for part in text.split(",") if part.strip()])
        allowed = parse_networks(WebhookSettings().egress_allow_cidrs)
    except ValueError as exc:
        raise ValueError(f"--egress-allow: {exc}") from None
    outside = [str(n) for n in networks if not within_any(n, allowed)]
    if outside or not networks:
        raise ValueError(
            "--egress-allow: each network must lie inside EGRESS_ALLOW_CIDRS"
            + (f" (not: {', '.join(outside)})" if outside else " (give at least one, or 'none')")
        )
    return [str(n) for n in networks]


# ``tenants.policy`` key of the fetch-by-URL prefixes (``core.url_prefixes.TENANT_POLICY_KEY``).
URL_FETCH_KEY = "url_fetch_prefixes"


def _shown_change(value: Any) -> Any:
    """A prefix list change as the audit row records it: None unchanged, "default" removed,
    else how many prefixes (not the prefixes: they name hosts)."""
    if value is _UNCHANGED:
        return None
    return "default" if value is None else len(value)


def _prefixes_value(text: str | None) -> Any:
    """``--url-fetch-prefixes`` as the value to store: a list of prefixes (``none``: an empty
    list), None for ``default``, ``_UNCHANGED`` when not given. ``ValueError`` for a prefix
    that is not one or lies outside the deployment's ``URL_FETCH_PREFIXES``."""
    if text is None:
        return _UNCHANGED
    word = text.strip().lower()
    if word in ("default", "none"):
        return None if word == "default" else []
    from specivo_speech.core.settings_fetch import UrlFetchSettings
    from specivo_speech.core.url_prefixes import parse_prefixes, within

    settings = UrlFetchSettings()
    http = settings.url_fetch_allow_http_loopback
    try:
        prefixes = parse_prefixes([part for part in text.split(",") if part.strip()], http_loopback=http)
    except ValueError as exc:
        raise ValueError(f"--url-fetch-prefixes: {exc}") from None
    allowed = parse_prefixes(settings.url_fetch_prefixes, http_loopback=http)
    outside = [p.text for p in prefixes if not within(p, allowed)]
    if outside or not prefixes:
        raise ValueError(
            "--url-fetch-prefixes: each prefix must lie inside URL_FETCH_PREFIXES"
            + (f" (not: {', '.join(outside)})" if outside else " (give at least one, or 'none')")
        )
    return [p.text for p in prefixes]


def _quota_values(args: argparse.Namespace) -> dict[str, int | float | None]:
    """``--max-priority`` and every ``--quota NAME=VALUE`` as values to store (None: the
    default); ``ValueError`` for an unknown name or a bad value."""
    pairs = [(quotas.MAX_PRIORITY, args.max_priority)] if args.max_priority is not None else []
    for item in args.quota:
        name, sep, text = item.partition("=")
        if not sep:
            raise ValueError(f"--quota takes NAME=VALUE, not {item!r}")
        pairs.append((name.strip(), text))
    return {name: quotas.parse(name, text) for name, text in pairs}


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


def _show(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    row = tenants.get_by_name(conn, args.name)
    if row is None:
        return _fail(f"no tenant named {args.name!r}")
    if args.cmd == "quotas":
        for name in quotas.QUOTAS:
            own = quotas.own_value(row.quotas, name)
            print(f"{name:28} {'default' if own is None else own}")
        for key in (EGRESS_KEY, URL_FETCH_KEY, "remote_vendors", "remote_regions"):
            print(f"{key:28} {_policy_shown(row.policy.get(key))}")
        return 0
    return _usage(conn, row.id, args)


def _policy_shown(value: Any) -> str:
    if value is None:
        return "default"
    if isinstance(value, list):
        return ",".join(map(str, value)) or "none"
    return repr(value)


def _usage(conn: Any, tenant_id: Any, args: argparse.Namespace) -> int:
    from datetime import UTC, datetime

    from specivo_speech.core.retention import usage_kept_from
    from specivo_speech.core.settings import RetentionSettings
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.store.repos import clock, usage

    def when(text: str | None, fallback: datetime) -> datetime:
        if text is None:
            return fallback
        value = datetime.fromisoformat(text)
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    groups = [g.strip() for g in args.group_by.split(",") if g.strip()]
    if not groups or any(g not in usage.GROUPS for g in groups):
        return _fail(f"--group-by takes a comma list of {', '.join(usage.GROUPS)}")
    now = clock.now(conn)
    try:
        start = when(args.start, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        end = when(args.end, now)
    except ValueError:
        return _fail("--from and --to take an ISO date or time")
    print(f"{'period':12} {'kind':14} {'model':28} {'records':>8} {'audio_s':>12} {'compute_s':>12}")
    for row in usage.sums(conn, TenantContext(tenant_id), start, end, groups):
        period = f"{row.period_start:%Y-%m-%d}" if row.period_start else "-"
        print(
            f"{period:12} {row.kind or '-':14} {row.model_id or '-':28} {row.records:>8} "
            f"{row.audio_ms / 1000:>12.1f} {row.compute_ms / 1000:>12.1f}"
        )
    kept_from = usage_kept_from(now, RetentionSettings().retention_limits().usage_months)
    if kept_from is not None and start < kept_from:
        print(
            f"note: usage records from before {kept_from:%Y-%m-%d} UTC may already be deleted "
            "(RETENTION_USAGE_MONTHS): these sums may be incomplete",
            file=sys.stderr,
        )
    return 0


def _purge(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    row = tenants.get_by_name(conn, args.name)
    if row is None:
        return _fail(f"no tenant named {args.name!r}")
    if not tenants.mark_deleting(conn, row.id):
        return _fail(f"tenant {args.name!r} is being purged already")
    _audit(conn, "tenant.purge_requested", row.id, ("tenant", str(row.id)))
    print(f"tenant {args.name} ({row.id}) marked for purge; the housekeeper deletes its data")
    return 0


def _create_key(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.store.repos import keys, tenants

    if args.scopes is None and not args.operator:
        return _fail("give --scopes, --operator or both")
    rpm = args.requests_per_minute
    if rpm is not None and not 0 <= rpm <= quotas.LIMIT_MAX:
        return _fail(f"--requests-per-minute must be 0 to {quotas.LIMIT_MAX}")
    scopes = keygen.parse_scopes(args.scopes) if args.scopes is not None else []
    if args.operator:
        scopes.append(keygen.OPERATOR)
    tenant = tenants.get_by_name(conn, args.tenant)
    if tenant is None and args.create_tenant:
        tenant = tenants.create(conn, name=args.tenant)
        _audit(conn, "tenant.created", tenant.id, ("tenant", str(tenant.id)))
    if tenant is None:
        return _fail(f"no tenant named {args.tenant!r}; create it with `specivo-speech tenants create {args.tenant}`")
    context = TenantContext(tenant.id)
    if any(k.name == args.name for k in keys.list_for_tenant(conn, context)):
        return _fail(f"tenant {args.tenant!r} has a key named {args.name!r}; pick another name")
    expires_in = None if args.expires_in_days is None else args.expires_in_days * 86400
    row, key = keys.create(conn, context, name=args.name, scopes=scopes, expires_in_secs=expires_in)
    if args.allow_remote:
        keys.set_remote_allowed(conn, row.prefix, True)
    if rpm:
        keys.set_rate_limits(conn, row.prefix, {"requests_per_minute": rpm})
    _audit(
        conn,
        "key.created",
        tenant.id,
        ("key", str(row.id)),
        prefix=row.prefix,
        scopes=scopes,
        operator=args.operator,
        expires_in_days=args.expires_in_days,
        requests_per_minute=rpm or None,
        remote_allowed=args.allow_remote or None,
    )
    print(key)
    print(_STORE_HINT, file=sys.stderr)
    return 0


def _state(key: KeyListing) -> str:
    if key.revoked_at:
        return "revoked"
    if key.expired:
        return "expired"
    return "active"


def _limit(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import keys

    raw = args.requests_per_minute.strip().lower()
    if raw not in ("none", "0") and not (raw.isdigit() and 0 < int(raw) <= quotas.LIMIT_MAX):
        return _fail("--requests-per-minute takes a whole number or 'none'")
    limits = None if raw in ("none", "0") else {"requests_per_minute": int(raw)}
    if not keys.set_rate_limits(conn, args.prefix, limits):
        return _fail(f"no active key with prefix {args.prefix!r}")
    _audit(
        conn,
        "key.limit_changed",
        _tenant_id_of(conn, args.prefix),
        ("key_prefix", args.prefix),
        prefix=args.prefix,
        requests_per_minute=limits["requests_per_minute"] if limits else 0,
    )
    print(f"key {args.prefix}: " + (f"{raw} requests per minute" if limits else "no rate limit"))
    return 0


def _tenant_id_of(conn: Any, prefix: str) -> Any:
    from specivo_speech.store.repos import keys, tenants

    owner = keys.owner_of_prefix(conn, prefix)
    row = tenants.get_by_name(conn, owner) if owner is not None else None
    return row.id if row is not None else None


def _revoke(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import keys

    owner = keys.owner_of_prefix(conn, args.prefix)
    if owner is None:
        return _fail(f"no active key with prefix {args.prefix!r}")
    if args.tenant is not None and owner != args.tenant:
        return _fail(f"key {args.prefix!r} belongs to tenant {owner!r}, not {args.tenant!r}; nothing revoked")
    tenant_id = _tenant_id_of(conn, args.prefix)
    keys.revoke_by_prefix(conn, args.prefix)
    _audit(conn, "key.revoked", tenant_id, ("key_prefix", args.prefix), prefix=args.prefix)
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
                        f"{_state(k):8} created={k.created_at:%Y-%m-%d} last_used={used}"
                    )
                return 0
            if args.cmd == "limit":
                return _limit(conn, args)
            return _revoke(conn, args)
    except ValueError as exc:
        return _fail(str(exc))
