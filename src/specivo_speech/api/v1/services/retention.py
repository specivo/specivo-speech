"""Retention at submit: the periods of the caller's tenant, checked request values, and
what a new file or job stores (``core.retention.source_expiry`` and ``new_job_expiry``).
Added in 0.2.0.

A request may shorten or lengthen its own period (``ttl_seconds`` on an upload,
``retention.transcript_days`` on a transcription), up to the deployment's cap: above it
the answer is 422 ``invalid_params`` with ``out_of_range``.
"""

from __future__ import annotations

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import FieldCode, FieldError, invalid_params
from specivo_speech.core import retention
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import tenants


def periods(conn: Connection, tenant: TenantContext, settings: Settings) -> retention.Periods:
    own = tenants.get_own(conn, tenant)
    return retention.resolve(settings.retention_limits(), own.retention if own else None)


def _beyond_cap(location: str, field: str, cap: int | None, unit: str) -> None:
    raise invalid_params(
        [
            FieldError(
                location=location,
                field=field,
                code=FieldCode.OUT_OF_RANGE,
                message=f"At most {cap} {unit} on this deployment.",
            )
        ]
    )


def check_ttl(settings: Settings, ttl_seconds: int | None, location: str = "form") -> None:
    """An upload's (or a fetch's, ``location="body"``) ``ttl_seconds`` within the deployment's source cap."""
    cap = settings.retention_limits().cap_secs("source_hours")
    if ttl_seconds is not None and cap is not None and ttl_seconds > cap:
        _beyond_cap(location, "ttl_seconds", cap, "seconds")


def check_transcript_days(settings: Settings, days: int | None, field: str = "retention.transcript_days") -> None:
    cap = settings.retention_limits().by_kind["transcript_days"].cap
    if days is not None and cap is not None and days > cap:
        _beyond_cap("body", field, cap, "days")
