"""Usage records: what work was done for a tenant, for quotas and reports. No content."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, case, delete, func, insert, null, select

from specivo_speech.core import metrics, pools
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import usage_records
from specivo_speech.store.types import any_true, utc_trunc

_MEDIA_KINDS = frozenset({pools.CONVERSION, pools.EDIT})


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
    # The call failed after its audio went out (a timeout, a reset, an error answer, an
    # answer that could not be read): the vendor may bill it; no cost is known.
    call_failed: bool = False

    def count_processed(self, tenant: TenantContext) -> None:
        """Its audio in ``speech_audio_seconds_processed_total`` (and, of the media pool's own
        work, in ``speech_media_seconds_total``). Call it after the commit of the transaction
        that added the record: one rolled back did not happen."""
        seconds, owner = max(0, self.audio_ms) / 1000, metrics.tenant(tenant.tenant_id)
        kind, model, location = (metrics.label(v) for v in (self.kind, self.model_id, self.location))
        metrics.AUDIO_PROCESSED.labels(kind, model, location, owner).inc(seconds)
        if self.kind in _MEDIA_KINDS:  # prepare counts in media_job
            metrics.MEDIA_SECONDS.labels(self.kind, owner).inc(seconds)


# One call to a remote engine (a usage record per call). Its audio is also in the job's own
# ``transcription`` record, so the audio quotas leave it out (``consumption``).
REMOTE_CALL = "remote_call"


@tenant_scoped
def add(conn: Connection, tenant: TenantContext, record: Usage) -> None:
    """The record. Once it is committed the caller counts its audio (``Usage.count_processed``)."""
    conn.execute(insert(usage_records).values(tenant_id=tenant.tenant_id, **_given(record)))


def _given(record: Usage) -> dict[str, Any]:
    """The fields that differ from their default (the column's too): the media worker may not
    name the columns of a remote call (``store.roles``)."""
    values = ((f.name, getattr(record, f.name), f.default) for f in fields(record))
    return {name: value for name, value, default in values if value != default}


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


@tenant_scoped
def sums(
    conn: Connection, tenant: TenantContext, start: datetime, end: datetime, group_by: Sequence[str]
) -> list[UsageSum]:
    """The tenant's usage in ``[start, end)``, summed per group (``GROUPS``; day before
    month when both are given), oldest period first, then kind and model.

    A remote call's audio is also in its job's own record: unless the sums are grouped by
    kind (each kind its own row), ``remote_call`` audio is left out of ``audio_ms`` so a
    job's audio counts once. Costs are not summed here."""
    period = "day" if "day" in group_by else "month" if "month" in group_by else None
    assert set(group_by) <= set(GROUPS)
    grouped: dict[str, Any] = {
        "period_start": utc_trunc(period, usage_records.c.at) if period else None,
        "kind": usage_records.c.kind if "kind" in group_by else None,
        "model_id": usage_records.c.model_id if "model" in group_by else None,
    }
    keys = [column for column in grouped.values() if column is not None]
    audio = usage_records.c.audio_ms
    if "kind" not in group_by:
        audio = case((usage_records.c.kind == REMOTE_CALL, 0), else_=usage_records.c.audio_ms)
    columns = [null().label(name) if column is None else column.label(name) for name, column in grouped.items()]
    stmt = (
        select(
            *columns,
            func.count().label("records"),
            func.coalesce(func.sum(audio), 0).label("audio_ms"),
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


@dataclass(frozen=True)
class Expired:
    """One page of ``expire``."""

    deleted: int
    last_id: int | None  # go on after this id; None: no old record in the page, stop


@cross_tenant
def expire(conn: Connection, before: datetime, after_id: int, limit: int) -> Expired:
    """Delete the records from before ``before`` among the next ``limit`` after ``after_id``,
    of every tenant, whatever its status.

    Pages go by id, through the primary key, so no index on ``at`` is needed: ids are given
    in the order the records are written, so the oldest come first. A page without an old
    record ends the run. That is a stop rule, not a proof: after a step of the clock old
    records may follow a whole page of newer ones, and then stay until those are old too
    (never the other way round: ``before`` is checked on every record deleted)."""
    page = (
        select(usage_records.c.id, usage_records.c.at)
        .where(usage_records.c.id > after_id)
        .order_by(usage_records.c.id)
        .limit(limit)
        .subquery()
    )
    last_id, old = conn.execute(select(func.max(page.c.id), func.count().filter(page.c.at < before))).one()
    if not old:
        return Expired(0, None)
    stmt = delete(usage_records).where(
        usage_records.c.id > after_id, usage_records.c.id <= last_id, usage_records.c.at < before
    )
    return Expired(conn.execute(stmt).rowcount, last_id)


@tenant_scoped
def remote_calls(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> list[dict[str, Any]]:
    """The job's remote calls in every attempt, per vendor and model: calls, failed calls,
    audio and cost (summed only when one currency; estimated when any part was). Added in
    0.4.0, for the job's ``remote_usage``."""
    stmt = (
        select(
            usage_records.c.vendor,
            usage_records.c.model_id,
            usage_records.c.currency,
            func.count().label("calls"),
            func.count().filter(usage_records.c.call_failed.is_(True)).label("failed"),
            func.coalesce(func.sum(usage_records.c.audio_ms), 0).label("audio_ms"),
            func.sum(usage_records.c.cost_micros).label("cost_micros"),
            any_true(usage_records.c.cost_estimated).label("estimated"),
        )
        .where(
            usage_records.c.tenant_id == tenant.tenant_id,
            usage_records.c.job_id == job_id,
            usage_records.c.kind == REMOTE_CALL,
        )
        .group_by(usage_records.c.vendor, usage_records.c.model_id, usage_records.c.currency)
        .order_by(usage_records.c.vendor, usage_records.c.model_id, usage_records.c.currency)
    )
    totals: dict[tuple[str, str], dict[str, Any]] = {}
    for row in conn.execute(stmt):
        total = totals.setdefault(
            (row.vendor or "", row.model_id or ""),
            {"vendor": row.vendor or "", "model": row.model_id or "", "calls": 0, "failed_calls": 0, "audio_ms": 0},
        )
        total["calls"] += int(row.calls)
        total["failed_calls"] += int(row.failed)
        total["audio_ms"] += int(row.audio_ms)
        if row.currency is not None and row.cost_micros is not None:
            total.setdefault("costs", []).append((row.currency, int(row.cost_micros), bool(row.estimated)))
    return [_with_cost(total) for total in totals.values()]


def _with_cost(total: dict[str, Any]) -> dict[str, Any]:
    costs = total.pop("costs", [])
    if len({currency for currency, _, _ in costs}) == 1:
        total["currency"] = costs[0][0]
        total["cost_micros"] = sum(cost for _, cost, _ in costs)
        total["cost_estimated"] = any(estimated for _, _, estimated in costs)
    else:
        total["cost_micros"] = None
    return total
