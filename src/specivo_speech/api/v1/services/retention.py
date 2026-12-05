"""Retention at submit: the periods of the caller's tenant, checked request values, and
what a new file or job stores (``core.retention``). Added in 0.2.0.

A request may shorten or lengthen its own period (``ttl_seconds`` on an upload,
``retention.transcript_days`` on a transcription), up to the deployment's cap: above it
the answer is 422 ``invalid_params`` with ``out_of_range``.
"""

from __future__ import annotations

from dataclasses import dataclass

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


def check_ttl(settings: Settings, ttl_seconds: int | None) -> None:
    """An upload's ``ttl_seconds`` within the deployment's source cap."""
    cap = settings.retention_limits().cap_secs("source_hours")
    if ttl_seconds is not None and cap is not None and ttl_seconds > cap:
        _beyond_cap("form", "ttl_seconds", cap, "seconds")


def check_transcript_days(settings: Settings, days: int | None, field: str = "retention.transcript_days") -> None:
    cap = settings.retention_limits().by_kind["transcript_days"].cap
    if days is not None and cap is not None and days > cap:
        _beyond_cap("body", field, cap, "days")


@dataclass(frozen=True)
class SourceExpiry:
    """What a new upload stores: seconds until it expires, and whether that counts again
    from the end of each job that reads it."""

    keep_secs: int | None
    after_use: bool


def source_expiry(own: retention.Periods, ttl_seconds: int | None) -> SourceExpiry:
    if ttl_seconds is not None:
        return SourceExpiry(ttl_seconds, after_use=False)
    keep = own.secs("source_hours")
    return SourceExpiry(keep, after_use=keep is not None)


@dataclass(frozen=True)
class JobExpiry:
    """What a new job stores: ``request["expiry"]`` and the seconds its record is kept."""

    request: dict[str, int | None]
    retain_secs: int | None


def job_expiry(own: retention.Periods, transcript_days: int | None = None) -> JobExpiry:
    values = retention.job_expiry(own, transcript_days=transcript_days)
    days = values["job_days"]
    return JobExpiry(values, None if days is None else days * retention.DAY)
