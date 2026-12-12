"""The audio of recognize calls in flight, for ``recognize_seconds_per_day``. Added in 0.4.0.

A row lives from the moment a call's length is known until its usage record replaces it
(``settle``, in the transaction that writes the record) or the call ends without one.
``expires_at`` bounds a row whose process was killed: past it the row counts nothing
(``consumption.recognized_audio_ms``), and the tenant's next ``settle`` deletes it.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Connection, delete, insert, or_

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import recognize_calls
from specivo_speech.store.types import utc_after, utcnow


@tenant_scoped
def reserve(conn: Connection, tenant: TenantContext, call_id: uuid.UUID, audio_ms: int, ttl_secs: float) -> None:
    """Count ``audio_ms`` as used until the call is settled, at most ``ttl_secs``."""
    values = {"id": call_id, "tenant_id": tenant.tenant_id, "audio_ms": audio_ms, "expires_at": utc_after(ttl_secs)}
    conn.execute(insert(recognize_calls).values(**values))


@tenant_scoped
def settle(conn: Connection, tenant: TenantContext, call_id: uuid.UUID) -> int:
    """Delete the call's row, and the tenant's rows past their expiry; how many."""
    t = recognize_calls
    stmt = delete(t).where(t.c.tenant_id == tenant.tenant_id, or_(t.c.id == call_id, t.c.expires_at <= utcnow()))
    return conn.execute(stmt).rowcount
