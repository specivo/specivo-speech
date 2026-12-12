"""The key files of the local profile: ``api-key`` (what a client sends) and ``secret-key``
(``SPEECH_SECRET_KEY``: it seals the vendor credentials stored in the database).

Both are made at the first start, readable by their owner only, and never printed or logged.
The API key belongs to the tenant ``local``, works only from this computer (``local_only``) and
has every scope, the operator's too: there is one user. The file is what counts: a key the
database does not know (the database was reset) is stored again, and there is never more than
one usable key.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from sqlalchemy import Connection

from specivo_speech.core import keys as keygen
from specivo_speech.core.settings_webhooks import SECRET_KEY_MIN_CHARS
from specivo_speech.core.tenant import TenantContext
from specivo_speech.local.datadir import DataDir, DataDirError, require_private
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import audit, keys, tenants
from specivo_speech.store.rows import KeyRow

TENANT = "local"
SCOPES = sorted((*keygen.SCOPES, keygen.OPERATOR))


def secret_key(data: DataDir) -> str:
    """The content of ``secret-key``, made when missing."""
    if not data.secret_key.exists():
        _write_new(data.secret_key, secrets.token_urlsafe(48))
    value = _read(data.secret_key)
    if len(value) < SECRET_KEY_MIN_CHARS:
        raise DataDirError(
            f"{data.secret_key} holds no key of {SECRET_KEY_MIN_CHARS} characters or more: restore it, or delete it "
            "for a new one (vendor credentials stored with the old one have to be added again)"
        )
    return value


def ensure_api_key(data: DataDir) -> None:
    """The key in ``api-key`` (made when missing) works, and no other one."""
    if not data.api_key.exists():
        _write_new(data.api_key, keygen.generate_key())
    _adopt(data)


def rotate_api_key(data: DataDir) -> None:
    """A new key in ``api-key``; the old one is revoked."""
    fresh = data.api_key.with_name("api-key.new")
    fresh.unlink(missing_ok=True)  # left by a rotation that was interrupted
    _write_new(fresh, keygen.generate_key())
    os.replace(fresh, data.api_key)
    _adopt(data)


def _adopt(data: DataDir) -> None:
    key = _read(data.api_key)
    if not key.startswith(keygen.KEY_PREFIX) or len(key) <= keygen.PREFIX_LEN:
        raise DataDirError(f"{data.api_key} holds no API key: run `specivo-speech local --rotate-key`")
    prefix = keygen.key_prefix(key)
    with begin() as conn:
        tenant = tenants.get_by_name(conn, TENANT) or tenants.create(conn, name=TENANT)
        context = TenantContext(tenant.id)
        usable = {row.id: row for row in keys.list_for_tenant(conn, context) if row.revoked_at is None}
        values = {
            "name": f"{TENANT} {prefix}",
            "scopes": SCOPES,
            "local_only": True,
            "remote_allowed": any(row.remote_allowed for row in usable.values()),  # as the key it replaces
        }
        row = keys.adopt(conn, context, key, **values)
        if row is None:
            raise DataDirError(f"the key in {data.api_key} was revoked: run `specivo-speech local --rotate-key`")
        if usable.pop(row.id, None) is None:
            _audit(conn, audit.Action.KEY_CREATED, row, scopes=list(keygen.SCOPES), operator=True)
        for revoked in usable.values():
            _audit(conn, audit.Action.KEY_REVOKED, revoked)


def _audit(conn: Connection, action: audit.Action, row: KeyRow, **details: object) -> None:
    entry = audit.AuditEntry(
        action,
        "cli",
        tenant_id=row.tenant_id,
        target_kind="key",
        target_id=str(row.id),
        details={"prefix": row.prefix, **details},
    )
    audit.record(conn, entry)


def _write_new(path: Path, value: str) -> None:
    """``value`` and a newline in a file that must not exist, never readable by others."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise DataDirError(f"cannot write {path}: {exc.strerror}") from None
    with os.fdopen(fd, "w") as file:
        file.write(value + "\n")
        file.flush()
        os.fsync(file.fileno())


def _read(path: Path) -> str:
    require_private(path)
    return path.read_text().strip()
