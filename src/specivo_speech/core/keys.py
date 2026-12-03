"""API keys: scopes, key generation and hashing, and the management CLI.

Keys belong to clients (table ``api_clients``) and are stored only as a SHA-256 hash
(table ``api_keys``). A key is a random 32-byte token, so a fast hash is enough: there
is nothing to guess. The plain key is printed once, at creation.

Scopes:

``recognize``  POST /api/v1/recognize only
``read``       GET on queues, files, transcripts, logs and models
``batch``      everything ``read`` allows, plus uploads and changes
``admin``      everything, including settings and GET /admin/status

Usage (connection settings from POSTGRES_*, as for ``specivo-speech migrate``)::

    specivo-speech keys create --name phone-bridge --scopes recognize
    specivo-speech keys add-key --name phone-bridge      # second key, for rotation
    specivo-speech keys list
    specivo-speech keys revoke ssk_AbCd1234
    specivo-speech keys disable --name phone-bridge      # all of its keys stop working
"""

from __future__ import annotations

import argparse
import hashlib
import secrets
import sys

SCOPES: tuple[str, ...] = ("recognize", "batch", "read", "admin")

# A granted scope also grants the scopes listed here.
_IMPLIES: dict[str, frozenset[str]] = {
    "admin": frozenset(SCOPES),
    "batch": frozenset({"batch", "read"}),
    "read": frozenset({"read"}),
    "recognize": frozenset({"recognize"}),
}

KEY_PREFIX = "ssk_"
_PREFIX_LEN = len(KEY_PREFIX) + 8


def effective_scopes(granted) -> frozenset[str]:
    out: set[str] = set()
    for scope in granted:
        out |= _IMPLIES.get(scope, frozenset())
    return frozenset(out)


def has_scope(granted, required: str) -> bool:
    return required in effective_scopes(granted)


def parse_scopes(text: str) -> list[str]:
    scopes = sorted({s.strip() for s in text.split(",") if s.strip()})
    unknown = [s for s in scopes if s not in SCOPES]
    if not scopes or unknown:
        raise ValueError(f"scopes must be a comma list of {', '.join(SCOPES)}; got {text!r}")
    return scopes


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def key_prefix(key: str) -> str:
    return key[:_PREFIX_LEN]


# ---------------------------------------------------------------------------
# Database operations (psycopg2, like the migration runner)
# ---------------------------------------------------------------------------


def _insert_key(cur, client_id) -> str:
    key = generate_key()
    cur.execute(
        "INSERT INTO api_keys (client_id, prefix, key_hash) VALUES (%s, %s, %s)",
        (client_id, key_prefix(key), hash_key(key)),
    )
    return key


def create_client(conn, name: str, scopes: list[str]) -> str:
    """Create a client with one key. Returns the plain key (shown once)."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO api_clients (name, scopes) VALUES (%s, %s) RETURNING id", (name, scopes))
        client_id = cur.fetchone()[0]
        key = _insert_key(cur, client_id)
    conn.commit()
    return key


def add_key(conn, name: str) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM api_clients WHERE name = %s", (name,))
        row = cur.fetchone()
        if row is None:
            raise LookupError(f"no client named {name!r}")
        key = _insert_key(cur, row[0])
    conn.commit()
    return key


def revoke_key(conn, prefix: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("UPDATE api_keys SET revoked_at = now() WHERE prefix = %s AND revoked_at IS NULL", (prefix,))
        changed = cur.rowcount == 1
    conn.commit()
    return changed


def set_client_active(conn, name: str, active: bool) -> bool:
    with conn.cursor() as cur:
        cur.execute("UPDATE api_clients SET active = %s WHERE name = %s", (active, name))
        changed = cur.rowcount == 1
    conn.commit()
    return changed


def list_keys(conn) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.name, array_to_string(c.scopes, ','), c.active, k.prefix,
                   k.created_at, k.last_used_at, k.revoked_at
            FROM api_clients c LEFT JOIN api_keys k ON k.client_id = c.id
            ORDER BY c.name, k.created_at
            """
        )
        return cur.fetchall()


def _create(conn, name: str, scopes: str) -> int:
    """``keys create``: print the new key; refuse a name that exists with a hint."""
    import psycopg2
    from psycopg2 import errorcodes

    try:
        key = create_client(conn, name, parse_scopes(scopes))
    except psycopg2.IntegrityError as exc:
        if exc.pgcode != errorcodes.UNIQUE_VIOLATION:
            raise
        print(
            f"error: a client named {name!r} exists; add a key to it with "
            f"`specivo-speech keys add-key --name {name}` or pick another name",
            file=sys.stderr,
        )
        return 1
    print(key)
    print("Store this key now; it is not shown again.", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    from specivo_speech.core.settings import load_database_settings

    ap = argparse.ArgumentParser(prog="specivo-speech keys", description="Manage API clients and keys.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create", help="create a client and its first key")
    p.add_argument("--name", required=True)
    p.add_argument("--scopes", required=True, help=f"comma list of {', '.join(SCOPES)}")
    p = sub.add_parser("add-key", help="add another key to a client (rotation)")
    p.add_argument("--name", required=True)
    sub.add_parser("list", help="list clients and keys (never the keys themselves)")
    p = sub.add_parser("revoke", help="revoke one key by its prefix")
    p.add_argument("prefix")
    for cmd in ("disable", "enable"):
        p = sub.add_parser(cmd, help=f"{cmd} a client and all of its keys")
        p.add_argument("--name", required=True)
    args = ap.parse_args(argv)
    # The server extra's driver: imported after parsing, so `keys --help` needs none.
    import psycopg2

    database = load_database_settings()
    database.require_database_password()
    conn = psycopg2.connect(**database.psycopg_params())
    try:
        if args.cmd == "create":
            return _create(conn, args.name, args.scopes)
        if args.cmd == "add-key":
            print(add_key(conn, args.name))
            print("Store this key now; it is not shown again.", file=sys.stderr)
        elif args.cmd == "list":
            for name, scopes, active, prefix, created, used, revoked in list_keys(conn):
                state = "disabled" if not active else ("revoked" if revoked else "active")
                print(
                    f"{name:24} {scopes:28} {prefix or '-':14} {state:8} "
                    f"created={created:%Y-%m-%d} last_used={used or '-'}"
                    if created
                    else f"{name:24} {scopes:28} (no keys)"
                )
        elif args.cmd == "revoke":
            if not revoke_key(conn, args.prefix):
                print(f"no active key with prefix {args.prefix!r}", file=sys.stderr)
                return 1
        else:
            if not set_client_active(conn, args.name, args.cmd == "enable"):
                print(f"no client named {args.name!r}", file=sys.stderr)
                return 1
    except (ValueError, LookupError, psycopg2.IntegrityError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
