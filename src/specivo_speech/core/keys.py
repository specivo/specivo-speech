"""API keys: scopes, key generation and hashing (no database access).

A key belongs to one tenant (table ``api_keys``) and is stored only as a SHA-256 hash.
A key is a random 32-byte token, so a fast hash is enough: there is nothing to guess.
The plain key is printed once, at creation (``specivo-speech keys create``, see
``cli/keys.py``).

Scopes of a tenant's key (``--scopes``):

``recognize``  POST /api/v1/recognize only
``read``       GET on files, transcripts, events and models
``batch``      everything ``read`` allows, plus uploads and changes
``webhooks``   the tenant's webhook endpoints and deliveries (added in 0.2.0)
``admin``      everything of its own tenant

``operator`` is the deployment's scope, not a tenant's: GET /v1/admin/status (the release,
database and blob store health, open jobs of every tenant by pool, the live workers). It is
granted only by ``keys create --operator``, never by ``--scopes``, and ``admin`` does not
imply it.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Iterable

SCOPES: tuple[str, ...] = ("recognize", "batch", "read", "webhooks", "admin")
OPERATOR = "operator"

# A granted scope also grants the scopes listed here.
_IMPLIES: dict[str, frozenset[str]] = {
    OPERATOR: frozenset({OPERATOR}),
    "admin": frozenset(SCOPES),
    "batch": frozenset({"batch", "read"}),
    "read": frozenset({"read"}),
    "recognize": frozenset({"recognize"}),
    "webhooks": frozenset({"webhooks"}),
}

KEY_PREFIX = "ssk_"
PREFIX_LEN = len(KEY_PREFIX) + 8


def effective_scopes(granted: Iterable[str]) -> frozenset[str]:
    out: set[str] = set()
    for scope in granted:
        out |= _IMPLIES.get(scope, frozenset())
    return frozenset(out)


def has_scope(granted: Iterable[str], required: str) -> bool:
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
    return key[:PREFIX_LEN]
