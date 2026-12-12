"""The audio of recognize calls in flight, for ``recognize_seconds_per_day``. Added in 0.4.0.

A row lives from the moment a call's length is known until its usage record replaces it
(``settle``, in the transaction that writes the record) or the call ends without one.
``expires_at`` bounds a row whose process was killed: past it the row counts nothing
(``consumption.recognized_audio``), and the housekeeper's sweep deletes it (``sweep``).

``lock`` makes a tenant's reservations run one after the other, whatever process they are
in, so each one sees the rows before it.
"""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import Connection, delete, func, insert, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import recognize_calls
from specivo_speech.store.types import utc_after, utcnow

_LOCK_NAME = b"recognize_calls:"


@tenant_scoped
def lock(conn: Connection, tenant: TenantContext, wait_secs: float) -> None:
    """Let this transaction's reservation run alone among the tenant's, waiting at most
    ``wait_secs`` (then the database refuses: ``engine.lock_refused``). The lock and both
    settings end with the transaction, so they hold through a transaction pooler.

    The tenant's row is not locked: a call never waits for a batch submission. The commit
    does not wait for the disk: a database that crashes loses at most the reservations of
    calls in flight. SQLite has one writer at a time anyway."""
    if conn.dialect.name != "postgresql":
        return
    key = int.from_bytes(hashlib.sha256(_LOCK_NAME + tenant.tenant_id.bytes).digest()[:8], "big", signed=True)
    conn.execute(
        select(
            func.set_config("lock_timeout", f"{max(1, int(wait_secs * 1000))}ms", True),
            func.set_config("synchronous_commit", "off", True),
        )
    )
    conn.execute(select(func.pg_advisory_xact_lock(key)))


@tenant_scoped
def reserve(conn: Connection, tenant: TenantContext, call_id: uuid.UUID, audio_ms: int, ttl_secs: float) -> None:
    """Count ``audio_ms`` as used until the call is settled, at most ``ttl_secs``."""
    values = {"id": call_id, "tenant_id": tenant.tenant_id, "audio_ms": audio_ms, "expires_at": utc_after(ttl_secs)}
    conn.execute(insert(recognize_calls).values(**values))


@tenant_scoped
def settle(conn: Connection, tenant: TenantContext, call_id: uuid.UUID) -> int:
    """Delete the call's row; how many (0: it has none, or expired and was swept)."""
    t = recognize_calls
    return conn.execute(delete(t).where(t.c.tenant_id == tenant.tenant_id, t.c.id == call_id)).rowcount


@cross_tenant
def sweep(conn: Connection) -> int:
    """Delete the rows past their expiry (their process was killed); how many."""
    return conn.execute(delete(recognize_calls).where(recognize_calls.c.expires_at <= utcnow())).rowcount
