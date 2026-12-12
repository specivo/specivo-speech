"""``specivo-speech remote``: remote engines (added in 0.4.0).

    specivo-speech remote credentials add --vendor V --endpoint URL [--region R] [--label L]
    specivo-speech remote credentials add --vendor V --tenant NAME [--endpoint URL] [--label L]
    specivo-speech remote credentials list [--tenant NAME]
    specivo-speech remote credentials remove --vendor V [--tenant NAME]
    specivo-speech remote tenant NAME [--vendors V1,V2] [--regions R1,R2] [--own-credentials on|off]
    # vendors "none"; regions "any"
    specivo-speech remote key PREFIX on|off
    specivo-speech remote show NAME

Audio leaves the deployment only when every level allows it (``core.remote_policy``): the
deployment (``REMOTE_ENGINES_ENABLED``), the tenant (``remote tenant NAME --vendors``), the
key (``remote key PREFIX on``, or ``keys create --allow-remote``) and the request
(``processing``, default ``any``); and a credential for the vendor exists.

A credential without ``--tenant`` is the deployment's (any tenant that allows the vendor
uses it, unless it has its own): its endpoint is any the egress rules allow, and its
``--region`` is the region the tenants' region lists are checked against when the
catalogue does not list that endpoint. With ``--tenant`` it is that tenant's own (used only
when the tenant has ``--own-credentials on``): its endpoint must be one the catalogue's
remote entries of the vendor list (``options.endpoints``; default the first), and its
region is the listed one. The secret is read from standard input (one line) or from the
environment variable ``--secret-env`` names, never from an argument (arguments show in
process lists and shell history), and sealed with a key derived from
``SPEECH_SECRET_KEY``. The endpoint is checked as the services check it: https, every
address public; a deployment credential may also use ``REMOTE_ENGINES_ALLOW_CIDRS``
and, with ``REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK``, http on loopback. Every change writes an
audit row (never the secret). Connection settings: DATABASE_*.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from specivo_speech.cli.keys import _audit, _connect, _fail
from specivo_speech.core import remote_policy


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specivo-speech remote", description="remote engines: credentials and policy")
    sub = ap.add_subparsers(dest="cmd", required=True)
    creds = sub.add_parser("credentials", help="vendor credentials of the deployment or a tenant")
    csub = creds.add_subparsers(dest="action", required=True)
    p = csub.add_parser("add", help="store a credential (replaces the vendor's credential of the same owner)")
    p.add_argument("--vendor", required=True, help="the vendor key of the catalogue's remote models")
    p.add_argument("--endpoint", default=None, help="the vendor API's base URL (https); a tenant's: a listed one")
    p.add_argument("--region", default=None, help="the deployment credential's region (an endpoint not listed)")
    p.add_argument("--label", default=None, help="a label for people")
    p.add_argument("--tenant", default=None, help="the tenant's own credential (default: the deployment's)")
    p.add_argument("--secret-env", default=None, metavar="VAR", help="read the secret from this variable, not stdin")
    p = csub.add_parser("list", help="list credentials (never their secrets)")
    p.add_argument("--tenant", default=None, help="a tenant's own (default: the deployment's)")
    p = csub.add_parser("remove", help="delete a credential")
    p.add_argument("--vendor", required=True)
    p.add_argument("--tenant", default=None)
    p = sub.add_parser("tenant", help="the vendors (and regions) a tenant allows")
    p.add_argument("name")
    p.add_argument("--vendors", default=None, help="comma list of vendor keys, or 'none'")
    p.add_argument("--regions", default=None, help="comma list of regions, or 'any'")
    p.add_argument(
        "--own-credentials",
        default=None,
        choices=("on", "off"),
        help="whether the tenant may store and use credentials of its own (default off)",
    )
    p = sub.add_parser("key", help="let a key send audio to remote engines, or stop it")
    p.add_argument("prefix")
    p.add_argument("state", choices=("on", "off"))
    p = sub.add_parser("show", help="a tenant's remote policy and the credentials it may use")
    p.add_argument("name")
    return ap


def _secret(args: argparse.Namespace) -> str:
    if args.secret_env:
        value = os.environ.get(args.secret_env, "")
    else:
        if sys.stdin.isatty():
            print("secret (one line): ", end="", file=sys.stderr, flush=True)
        value = sys.stdin.readline()
    value = value.strip()
    if not value or len(value) > 4096 or any(not 0x21 <= ord(c) <= 0x7E for c in value):
        raise ValueError("the secret must be one line of 1 to 4096 printable characters without spaces")
    return value


def _tenant(conn: Any, name: str | None) -> Any:
    """The tenant's row (None for the deployment); ``ValueError`` for an unknown name."""
    if name is None:
        return None
    from specivo_speech.store.repos import tenants

    row = tenants.get_by_name(conn, name)
    if row is None:
        raise ValueError(f"no tenant named {name!r}")
    return row


def _endpoint(args: argparse.Namespace, owner: Any, vendor: str) -> tuple[str, str | None]:
    """The credential's endpoint (normalised) and stored region; ``ValueError`` otherwise."""
    if owner is None:
        if args.endpoint is None:
            raise ValueError("--endpoint is required for the deployment's credential")
        region = remote_policy.parse_names([args.region], "region")[0] if args.region else None
        return remote_policy.normal_endpoint(args.endpoint), region
    if args.region is not None:
        raise ValueError("--region is the deployment credential's; a tenant's region is the listed endpoint's")
    from specivo_speech.core.settings import load_engine_settings
    from specivo_speech.registry import catalogue

    entries = catalogue.load(load_engine_settings().models_overlay_dir)
    return remote_policy.tenant_endpoint(args.endpoint, catalogue.vendor_endpoints(entries, vendor)).url, None


def _add(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.core.ids import new_id
    from specivo_speech.core.settings import load_remote_settings
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.net import egress
    from specivo_speech.net import vendor_credentials as credentials
    from specivo_speech.store.repos import vendor_credentials
    from specivo_speech.store.repos.vendor_credentials import NewCredential

    vendor = remote_policy.parse_names([args.vendor])[0]
    owner = _tenant(conn, args.tenant)
    endpoint, region = _endpoint(args, owner, vendor)
    settings = load_remote_settings()
    box = credentials.box(settings)
    if box is None:
        return _fail("SPEECH_SECRET_KEY is not set: credentials cannot be sealed")
    scope = "tenant" if owner is not None else "deployment"
    try:
        target = credentials.check_endpoint(endpoint, credentials.endpoint_policy(settings, scope))
    except egress.EgressRefused as exc:
        return _fail(f"--endpoint: {exc}")
    secret = _secret(args)
    tenant_id = owner.id if owner is not None else None
    new = NewCredential(
        id=new_id(),
        vendor=vendor,
        endpoint=endpoint,
        sealed_secret=credentials.seal(box, secret, tenant_id, vendor, endpoint),
        label=args.label,
        region=region,
    )
    if owner is None:
        replaced = vendor_credentials.get_deployment(conn, vendor) is not None
        row = vendor_credentials.put_deployment(conn, new)
    else:
        context = TenantContext(owner.id)
        replaced = vendor_credentials.get_for_vendor(conn, context, vendor) is not None
        row = vendor_credentials.put(conn, context, new)
    _audit(
        conn,
        "vendor_credential.created",
        tenant_id,
        ("vendor_credential", str(row.id)),
        vendor=vendor,
        scope=scope,
        region=region,
        endpoint_host=target.host,
        replaced=replaced,
    )
    print(f"stored the {scope} credential for {vendor} ({row.id})")
    return 0


def _list(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.store.repos import vendor_credentials

    owner = _tenant(conn, args.tenant)
    if owner is None:
        rows = vendor_credentials.list_deployment(conn)
    else:
        rows = vendor_credentials.list_own(conn, TenantContext(owner.id))
    for row in rows:
        print(f"{row.vendor:20} {row.scope:10} {row.region or '-':16} {row.endpoint} {row.label or ''}".rstrip())
    return 0


def _remove(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.store.repos import vendor_credentials

    owner = _tenant(conn, args.tenant)
    if owner is None:
        row = vendor_credentials.get_deployment(conn, args.vendor)
        removed = row is not None and vendor_credentials.delete_deployment(conn, args.vendor)
    else:
        row = vendor_credentials.get_for_vendor(conn, TenantContext(owner.id), args.vendor)
        removed = row is not None and vendor_credentials.delete_own(conn, TenantContext(owner.id), row.id) is not None
    if not removed or row is None:
        return _fail(f"no credential for {args.vendor!r}")
    scope = "tenant" if owner is not None else "deployment"
    tenant_id = owner.id if owner is not None else None
    _audit(
        conn, "vendor_credential.deleted", tenant_id, ("vendor_credential", str(row.id)), vendor=row.vendor, scope=scope
    )
    print(f"removed the {scope} credential for {row.vendor}")
    return 0


def _names_value(text: str | None, kind: str, empty: str) -> Any:
    """A comma list to store; ``empty`` (``none`` / ``any``): the empty list or None."""
    if text is None:
        return _UNCHANGED
    if text.strip().lower() == empty:
        return [] if empty == "none" else None
    return remote_policy.parse_names([p for p in text.split(",") if p.strip()], kind)


_UNCHANGED: Any = object()


def _tenant_changes(args: argparse.Namespace) -> dict[str, Any]:
    """The ``tenants.policy`` entries to set (None removes one); only those given."""
    vendors = _names_value(args.vendors, "vendor", "none")
    own = _UNCHANGED if args.own_credentials is None else (True if args.own_credentials == "on" else None)
    changes = {
        remote_policy.TENANT_VENDORS_KEY: vendors if vendors is _UNCHANGED else (vendors or None),
        remote_policy.TENANT_REGIONS_KEY: _names_value(args.regions, "region", "any"),
        remote_policy.TENANT_OWN_CREDENTIALS_KEY: own,
    }
    return {name: value for name, value in changes.items() if value is not _UNCHANGED}


_SHOWN = {  # how a removed entry shows in the audit row
    remote_policy.TENANT_VENDORS_KEY: "none",
    remote_policy.TENANT_REGIONS_KEY: "any",
    remote_policy.TENANT_OWN_CREDENTIALS_KEY: False,
}


def _set_tenant(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import tenants

    changes = _tenant_changes(args)
    if not changes:
        return _fail("give --vendors, --regions, --own-credentials or several")
    row = _tenant(conn, args.name)
    for name, value in changes.items():
        tenants.set_policy(conn, row.id, name, value)
    shown = {name: _SHOWN[name] if value is None else value for name, value in changes.items()}
    _audit(conn, "tenant.settings_changed", row.id, ("tenant", str(row.id)), **shown)
    return 0


def _key(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.store.repos import keys, tenants

    allowed = args.state == "on"
    owner = keys.owner_of_prefix(conn, args.prefix)
    if owner is None or not keys.set_remote_allowed(conn, args.prefix, allowed):
        return _fail(f"no active key with prefix {args.prefix!r}")
    row = tenants.get_by_name(conn, owner)
    _audit(
        conn,
        "key.remote_changed",
        row.id if row is not None else None,
        ("key_prefix", args.prefix),
        prefix=args.prefix,
        remote_allowed=allowed,
    )
    print(f"key {args.prefix}: remote engines {'allowed' if allowed else 'not allowed'}")
    return 0


def _show(conn: Any, args: argparse.Namespace) -> int:
    from specivo_speech.core.settings import load_remote_settings
    from specivo_speech.core.tenant import TenantContext
    from specivo_speech.store.repos import vendor_credentials

    row = _tenant(conn, args.name)
    vendors = row.policy.get(remote_policy.TENANT_VENDORS_KEY) or []
    regions = row.policy.get(remote_policy.TENANT_REGIONS_KEY)
    own = row.policy.get(remote_policy.TENANT_OWN_CREDENTIALS_KEY) is True
    print(f"{'deployment':16} {'enabled' if load_remote_settings().remote_engines_enabled else 'disabled'}")
    print(f"{'vendors':16} {','.join(vendors) or 'none'}")
    print(f"{'regions':16} {'any' if regions is None else ','.join(regions) or 'none'}")
    print(f"{'own credentials':16} {'on' if own else 'off'}")
    for vendor, found in sorted(vendor_credentials.by_vendor(conn, TenantContext(row.id), own=own).items()):
        print(f"{'credential':16} {vendor} {found.scope} {found.endpoint} {found.region or '-'}")
    return 0


_COMMANDS = {
    ("credentials", "add"): _add,
    ("credentials", "list"): _list,
    ("credentials", "remove"): _remove,
    ("tenant", None): _set_tenant,
    ("key", None): _key,
    ("show", None): _show,
}


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    run = _COMMANDS[(args.cmd, getattr(args, "action", None))]
    try:
        with _connect() as conn:
            return run(conn, args)
    except ValueError as exc:
        return _fail(str(exc))
