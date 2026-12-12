"""``GET /v1/usage`` (sums of the tenant's usage records) and ``GET /v1/quotas`` (its
limits and what counts against them now)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import FieldCode, FieldError, invalid_params
from specivo_speech.api.v1.schemas.usage import USAGE_MAX_DAYS, QuotaLimits, Quotas, QuotaUse, UsageList, UsageQuery
from specivo_speech.api.v1.services.admission import GB, HOUR_MS
from specivo_speech.core import quotas, retention
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import clock, consumption, tenants, usage


def _bad_period(field: str, message: str) -> Exception:
    return invalid_params([FieldError(location="query", field=field, code=FieldCode.INVALID_VALUE, message=message)])


def _period(now: datetime, query: UsageQuery) -> tuple[datetime, datetime]:
    end = query.end or now
    start = query.start or end.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start >= end:
        raise _bad_period("from", "`from` must be before `to`.")
    if end - start > timedelta(days=USAGE_MAX_DAYS):
        raise _bad_period("to", f"At most {USAGE_MAX_DAYS} days per query.")
    return start, end


def _sums(conn: Connection, tenant: TenantContext, query: UsageQuery, settings: Settings) -> UsageList:
    now = clock.now(conn)
    start, end = _period(now, query)
    rows = usage.sums(conn, tenant, start, end, query.groups())
    return UsageList.model_validate(
        {
            "from": start,
            "to": end,
            "group_by": query.groups(),
            "records_from": retention.usage_kept_from(now, settings.retention_limits().usage_months),
            "data": [row.__dict__ for row in rows],
        }
    )


async def usage_sums(tenant: TenantContext, query: UsageQuery, settings: Settings) -> UsageList:
    async with abegin(tenant) as conn:
        return await conn.run_sync(_sums, tenant, query, settings)


def _none_when_zero(value: float, integer: bool) -> Any:
    if not value:
        return None
    return int(value) if integer else value


def _quotas(conn: Connection, tenant: TenantContext, settings: Settings) -> Quotas:
    own = tenants.get_own(conn, tenant)
    held = own.quotas if own else None
    values = {
        name: _none_when_zero(quotas.limit(held, name, settings), quota.integer)
        for name, quota in quotas.QUOTAS.items()
        if name != quotas.MAX_PRIORITY
    }
    found = consumption.open_jobs(conn, tenant)

    def hours(ms: int) -> float:
        return round(ms / HOUR_MS, 3)

    day = consumption.used_audio_ms(conn, tenant, "day")
    month = consumption.used_audio_ms(conn, tenant, "month")
    used = QuotaUse(
        queued_jobs=found.queued_jobs,
        queued_audio_hours=hours(found.queued_audio_ms),
        audio_hours_today=hours(day + found.open_audio_ms),
        audio_hours_this_month=hours(month + found.open_audio_ms),
        recognize_seconds_today=round(consumption.recognized_audio(conn, tenant).total / 1000, 3),
        storage_gb=round(consumption.storage(conn, tenant).total / GB, 3),
    )
    limits = QuotaLimits(max_priority=quotas.max_priority(held), **values)
    return Quotas(limits=limits, used=used)


async def quota_view(tenant: TenantContext, settings: Settings) -> Quotas:
    async with abegin(tenant) as conn:
        return await conn.run_sync(_quotas, tenant, settings)
