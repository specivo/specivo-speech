"""Usage records: what work was done for a tenant, for quotas and reports. No content."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, func, insert, literal_column, null, select

from specivo_speech.core import metrics, pools
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import usage_records
from specivo_speech.store.types import UTCDateTime


@dataclass(frozen=True)
class Usage:
    kind: str
    key_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    model_id: str | None = None
    audio_ms: int = 0
    compute_ms: int = 0
    device: str | None = None
    # A remote call (kind ``remote_call``, added in 0.4.0): where it went and what it cost.
    location: str = "local"
    vendor: str | None = None
    bytes_out: int | None = None
    cost_micros: int | None = None
    currency: str | None = None
    cost_estimated: bool = False
    vendor_request_id: str | None = None


# One call to a remote engine (a usage record per call). Its audio is also in the job's own
# ``transcription`` record, so the audio quotas leave it out (``consumption``).
REMOTE_CALL = "remote_call"

_MEDIA_KINDS = frozenset({pools.CONVERSION, pools.EDIT})


@tenant_scoped
def add(conn: Connection, tenant: TenantContext, record: Usage) -> None:
    """The record, and its audio in ``speech_audio_seconds_processed_total`` (counted when
    written: a transaction rolled back after it is still counted)."""
    conn.execute(insert(usage_records).values(tenant_id=tenant.tenant_id, **asdict(record)))
    labels = (
        metrics.label(record.kind),
        metrics.label(record.model_id),
        metrics.label(record.location),
        metrics.tenant(tenant.tenant_id),
    )
    metrics.AUDIO_PROCESSED.labels(*labels).inc(max(0, record.audio_ms) / 1000)
    if record.kind in _MEDIA_KINDS:  # the media pool's own work (prepare counts in media_job)
        metrics.MEDIA_SECONDS.labels(record.kind, labels[3]).inc(max(0, record.audio_ms) / 1000)


# What the sums of ``sums`` may be grouped by.
GROUPS = ("day", "month", "kind", "model")


@dataclass(frozen=True)
class UsageSum:
    period_start: datetime | None  # the UTC day or month (grouped by day or month)
    kind: str | None
    model_id: str | None
    records: int
    audio_ms: int
    compute_ms: int


def _truncated(period: str) -> Any:
    """The record's UTC day or month. Literal arguments (from ``GROUPS`` only), so the
    SELECT and the GROUP BY are the same expression for PostgreSQL."""
    unit, zone = literal_column(f"'{period}'"), literal_column("'UTC'")
    return func.date_trunc(unit, usage_records.c.at, zone, type_=UTCDateTime())


@tenant_scoped
def sums(
    conn: Connection, tenant: TenantContext, start: datetime, end: datetime, group_by: Sequence[str]
) -> list[UsageSum]:
    """The tenant's usage in ``[start, end)``, summed per group (``GROUPS``; day before
    month when both are given), oldest period first, then kind and model."""
    period = "day" if "day" in group_by else "month" if "month" in group_by else None
    assert set(group_by) <= set(GROUPS)
    grouped: dict[str, Any] = {
        "period_start": _truncated(period) if period else None,
        "kind": usage_records.c.kind if "kind" in group_by else None,
        "model_id": usage_records.c.model_id if "model" in group_by else None,
    }
    keys = [column for column in grouped.values() if column is not None]
    columns = [null().label(name) if column is None else column.label(name) for name, column in grouped.items()]
    stmt = (
        select(
            *columns,
            func.count().label("records"),
            func.coalesce(func.sum(usage_records.c.audio_ms), 0).label("audio_ms"),
            func.coalesce(func.sum(usage_records.c.compute_ms), 0).label("compute_ms"),
        )
        .where(usage_records.c.tenant_id == tenant.tenant_id, usage_records.c.at >= start, usage_records.c.at < end)
        .group_by(*keys)
        .order_by(*keys)
    )
    return [
        UsageSum(row.period_start, row.kind, row.model_id, int(row.records), int(row.audio_ms), int(row.compute_ms))
        for row in conn.execute(stmt)
    ]
