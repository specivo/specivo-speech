"""The transactional outbox: events written in the transaction of the change they report.

Nothing consumes them yet; the webhook dispatcher (a later change) reads the
undispatched ones and delivers them per endpoint.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Connection, insert

from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import identity
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import outbox_events


@tenant_scoped
def add(
    conn: Connection,
    tenant: TenantContext,
    *,
    event_type: str,
    subject_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> uuid.UUID:
    event_id = new_id()
    conn.execute(
        insert(outbox_events).values(
            **identity(event_id), tenant_id=tenant.tenant_id, type=event_type, subject_id=subject_id, payload=payload
        )
    )
    return event_id
