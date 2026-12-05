"""Signatures by the Standard Webhooks specification, and the endpoint secrets.

Why this scheme: it is the one the design names, it is a published specification with
verification libraries in many languages (``standardwebhooks``, Svix's libraries), and it
covers what a receiver needs: an id to deduplicate, a timestamp against replay, and
several signatures at once while a secret is rotated.

- Secret: 32 random bytes, shown to the client once as ``whsec_`` + base64.
- Headers: ``webhook-id`` (the event id, the same on every attempt and redelivery),
  ``webhook-timestamp`` (Unix seconds of this attempt), ``webhook-signature``.
- Signature: ``v1,`` + base64(HMAC-SHA256(secret, f"{id}.{timestamp}.{body}")); after a
  rotation two of them, separated by a space, until the old secret expires (24 hours).
- Receivers check one of the signatures over the raw body, refuse a timestamp more than
  5 minutes off, and deduplicate by ``webhook-id``.

At rest the secret is sealed (``core.secrets``), bound to its tenant and endpoint.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from collections.abc import Sequence

from specivo_speech.core.secrets import SecretBox

SECRET_PREFIX = "whsec_"
SECRET_BYTES = 32
# How long a rotated-out secret still signs.
PREVIOUS_SECRET_SECS = 24 * 3600
# What receivers should accept, and what the verification helper uses.
TOLERANCE_SECS = 5 * 60


def new_secret() -> bytes:
    return secrets.token_bytes(SECRET_BYTES)


def shown(secret: bytes) -> str:
    """The form a client receives once: ``whsec_<base64>``."""
    return SECRET_PREFIX + base64.b64encode(secret).decode()


def _context(tenant_id: uuid.UUID, endpoint_id: uuid.UUID) -> str:
    return f"webhook_endpoint:{tenant_id}:{endpoint_id}"


def seal(box: SecretBox, secret: bytes, tenant_id: uuid.UUID, endpoint_id: uuid.UUID) -> str:
    return box.seal(secret, _context(tenant_id, endpoint_id))


def unseal(box: SecretBox, sealed: str, tenant_id: uuid.UUID, endpoint_id: uuid.UUID) -> bytes:
    return box.open(sealed, _context(tenant_id, endpoint_id))


def signature(secret: bytes, msg_id: str, timestamp: int, body: bytes) -> str:
    signed = f"{msg_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(secret, signed, hashlib.sha256).digest()).decode()


def headers(secrets_: Sequence[bytes], msg_id: str, timestamp: int, body: bytes) -> dict[str, str]:
    """The three headers of one attempt, signed with every secret given (current first)."""
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": " ".join(signature(s, msg_id, timestamp, body) for s in secrets_),
    }


class InvalidSignature(Exception):
    pass


def verify(secret: str, body: bytes, received: dict[str, str], now: int) -> None:
    """What a receiver does (for tests and the documentation's example): the timestamp
    within ``TOLERANCE_SECS``, and one of the signatures matching. ``secret`` is the
    ``whsec_`` form. Raises ``InvalidSignature``."""
    key = base64.b64decode(secret.removeprefix(SECRET_PREFIX))
    lowered = {k.lower(): v for k, v in received.items()}
    try:
        msg_id, timestamp = lowered["webhook-id"], int(lowered["webhook-timestamp"])
        offered = lowered["webhook-signature"].split(" ")
    except (KeyError, ValueError) as exc:
        raise InvalidSignature("missing or malformed headers") from exc
    if abs(now - timestamp) > TOLERANCE_SECS:
        raise InvalidSignature("timestamp outside the tolerance")
    expected = signature(key, msg_id, timestamp, body)
    if not any(hmac.compare_digest(expected, s) for s in offered):
        raise InvalidSignature("no matching signature")
