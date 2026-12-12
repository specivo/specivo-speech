"""A fetch URL at rest: sealed with ``SPEECH_SECRET_KEY`` (``core.secrets``), bound to its
tenant and file, because its query often holds a signature (a presigned URL)."""

from __future__ import annotations

import uuid

from specivo_speech.core.secrets import SecretBox


def _context(tenant_id: uuid.UUID, file_id: uuid.UUID) -> str:
    return f"url_fetch:{tenant_id}:{file_id}"


def seal(box: SecretBox, url: str, tenant_id: uuid.UUID, file_id: uuid.UUID) -> str:
    return box.seal(url.encode(), _context(tenant_id, file_id))


def unseal(box: SecretBox, sealed: str, tenant_id: uuid.UUID, file_id: uuid.UUID) -> str:
    """The URL; ``core.secrets.SecretUnavailable`` when it cannot be opened."""
    return box.open(sealed, _context(tenant_id, file_id)).decode()
