"""Secrets at rest: sealed with a key from the environment, never stored in clear.

A secret the service must use again in clear (a webhook signing secret: HMAC needs it)
cannot be hashed like an API key. It is sealed with AES-256-GCM under a key derived from
``SPEECH_SECRET_KEY``, so a database dump alone does not reveal it. The sealed form is

    v1.<key id>.<base64url(nonce || ciphertext || tag)>

The key id (12 hex characters of a hash of the key) names the key that sealed it, so the
key can be rotated: set the new key, list the old one in ``SPEECH_PREVIOUS_SECRET_KEYS``,
and every secret sealed with either key still opens. The associated data binds a sealed
value to the row it belongs to (``context``): copied into another row it does not open.

Each kind of secret may use its own derived key (``purpose``, the HKDF info): the same
``SPEECH_SECRET_KEY`` gives a different AES key per purpose, so a sealed value of one kind
never opens as another. Webhook and URL-fetch secrets use the default purpose; vendor
credentials of remote engines use ``VENDOR_CREDENTIALS``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_VERSION = "v1"
_NONCE_BYTES = 12
_INFO = b"specivo-speech sealed secrets v1"
# The derived key of vendor credentials (remote engines, added in 0.4.0).
VENDOR_CREDENTIALS = b"specivo-speech vendor credentials v1"


class SecretUnavailable(Exception):
    """A sealed secret cannot be opened: no key with its id, or it was tampered with."""


@dataclass(frozen=True, slots=True)
class _Key:
    key_id: str
    aead: AESGCM


def _key(material: str, purpose: bytes = _INFO) -> _Key:
    raw = material.encode()
    key_id = hashlib.sha256(b"specivo-speech key id\x00" + raw).hexdigest()[:12]
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=purpose).derive(raw)
    return _Key(key_id, AESGCM(derived))


class SecretBox:
    """Seals with the current key; opens with the current key or any earlier one.
    ``purpose``: the HKDF info the AES key is derived with (one key per kind of secret)."""

    def __init__(self, current: str, previous: Sequence[str] = (), *, purpose: bytes = _INFO) -> None:
        self._current = _key(current, purpose)
        self._keys = {k.key_id: k for k in (_key(m, purpose) for m in previous)}
        self._keys[self._current.key_id] = self._current

    @property
    def key_id(self) -> str:
        return self._current.key_id

    def seal(self, plaintext: bytes, context: str) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._current.aead.encrypt(nonce, plaintext, context.encode())
        token = base64.urlsafe_b64encode(nonce + sealed).decode().rstrip("=")
        return f"{_VERSION}.{self._current.key_id}.{token}"

    def open(self, sealed: str, context: str) -> bytes:
        parts = sealed.split(".")
        if len(parts) != 3 or parts[0] != _VERSION:
            raise SecretUnavailable("not a sealed secret")
        key = self._keys.get(parts[1])
        if key is None:
            raise SecretUnavailable("sealed with a key that is not configured")
        try:
            data = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))
            return key.aead.decrypt(data[:_NONCE_BYTES], data[_NONCE_BYTES:], context.encode())
        except (InvalidTag, binascii.Error, ValueError) as exc:
            raise SecretUnavailable("the sealed secret does not open") from exc


def secret_box(current: str | None, previous: Sequence[str] = (), *, purpose: bytes = _INFO) -> SecretBox | None:
    """The box of these keys; None without a current key."""
    return SecretBox(current, previous, purpose=purpose) if current else None
