"""Checks of the settings (no database, no system calls)."""

from __future__ import annotations

import ipaddress

from specivo_speech.doctor import Result, failed, passed, warned

_EVERYWHERE = {"*", "0.0.0.0/0", "::/0", "0.0.0.0", "::"}


def _networks(value: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network] | None:
    nets = []
    for item in (v.strip() for v in value.split(",")):
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            return None
    return nets


def forwarded_allow_ips(proxy_headers: bool, value: str) -> Result:
    """Whose ``X-Forwarded-For`` sets the client address (the key's networks, the
    throttle and the audit log trust it)."""
    name = "forwarded_allow_ips"
    if not proxy_headers:
        return passed(name, "PROXY_HEADERS=false: the peer's address is the client's")
    items = {v.strip() for v in value.split(",") if v.strip()}
    if items & _EVERYWHERE:
        return failed(name, "FORWARDED_ALLOW_IPS trusts every peer: any client can choose its own address")
    nets = _networks(value)
    if nets is None:
        return warned(name, "FORWARDED_ALLOW_IPS holds a value that is not an address or network")
    # Wider than any private range (10.0.0.0/8, fc00::/7): close to every peer.
    broad = [str(n) for n in nets if n.prefixlen < (8 if n.version == 4 else 7)]
    if broad:
        return failed(name, f"FORWARDED_ALLOW_IPS trusts networks this wide: {', '.join(broad[:3])}")
    public = [str(n) for n in nets if n.is_global]
    if public:
        return warned(name, f"FORWARDED_ALLOW_IPS trusts public networks ({', '.join(public[:3])})")
    return passed(name, f"forwarding headers trusted from {len(nets)} private or loopback networks")


def egress_allow_cidrs(cidrs: tuple[str, ...] | list[str]) -> Result:
    name = "egress_allow_cidrs"
    if not cidrs:
        return passed(name, "webhooks reach public addresses only")
    if {c.strip() for c in cidrs} & _EVERYWHERE:
        return failed(name, "EGRESS_ALLOW_CIDRS allows every address: webhooks can reach the internal network")
    return warned(name, f"webhooks may reach {len(cidrs)} internal networks (EGRESS_ALLOW_CIDRS)")


def environment(value: str) -> Result:
    if value.strip().lower() == "development":
        return warned("environment", "ENVIRONMENT=development: development defaults (passwords) are accepted")
    return passed("environment", f"ENVIRONMENT={value}")


def secret_key(configured: bool) -> Result:
    if not configured:
        return warned("secret_key", "SPEECH_SECRET_KEY is not set: webhook endpoints cannot be created")
    return passed("secret_key", "SPEECH_SECRET_KEY is set")


def api_docs(enabled: bool) -> Result:
    if enabled:
        return warned("api_docs", "API_DOCS_ENABLED=true: /docs and the OpenAPI document are served without a key")
    return passed("api_docs", "the API documentation is not served")


def migrate_on_start(enabled: bool, is_owner: bool | None) -> Result:
    name = "migrate_on_start"
    if not enabled:
        return passed(name, "MIGRATE_ON_START=false: the schema is migrated as a separate step")
    if is_owner is False:
        return failed(name, "MIGRATE_ON_START=true with a data role: start-up cannot migrate (no DDL rights)")
    return warned(name, "MIGRATE_ON_START=true: this process connects as a role that may change the schema")


def db_url(url: str | None, migration_url: str | None, pooler: str) -> Result:
    """``DATABASE_URL`` and ``MIGRATION_DATABASE_URL``: PostgreSQL, no credentials, and no
    startup ``options`` behind a pooler (PgBouncer refuses unknown startup parameters)."""
    from specivo_speech.core.settings_database import parse_database_url

    name = "db_url"
    if url is None:
        return failed(name, "DATABASE_URL is not set")
    try:
        address = parse_database_url(url, "DATABASE_URL")
        if migration_url is not None:
            parse_database_url(migration_url, "MIGRATION_DATABASE_URL")
    except ValueError as exc:
        return failed(name, str(exc))
    if pooler != "none" and address.param("options") is not None:
        return warned(
            name,
            "DATABASE_URL sets options= behind a pooler: PgBouncer refuses it unless ignore_startup_parameters "
            "or track_extra_parameters lists it; set per-role settings with ALTER ROLE ... SET instead",
        )
    extra = ", MIGRATION_DATABASE_URL" if migration_url is not None else ""
    return passed(name, f"DATABASE_URL{extra}: PostgreSQL, no credentials in the URL")
