"""Usage records: what work was done for a tenant, for quotas and reports. No content."""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import Connection, insert

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import usage_records


@dataclass(frozen=True)
class Usage:
    kind: str
    key_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    model_id: str | None = None
    audio_ms: int = 0
    compute_ms: int = 0
    device: str | None = None


@tenant_scoped
def add(conn: Connection, tenant: TenantContext, record: Usage) -> None:
    conn.execute(insert(usage_records).values(tenant_id=tenant.tenant_id, **asdict(record)))
