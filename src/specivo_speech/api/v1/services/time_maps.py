"""``GET /v1/edits/{id}/time-map``: an edit's time map, or composed from an earlier file.
Added in 0.3.0.

Without ``relative_to`` it is the map in the job's result (``result.time_map``): from
the edit's input onto its output. With ``relative_to=<file id>`` the service walks back
from the edit's input: a file made by a conversion or an edit (``role`` ``converted`` or
``edited``) was written by a succeeded job of the file it was made from
(``derived_from_id``), whose result holds that step's map. When the walk reaches the
file asked for, the maps of the chain are composed (``core.timemap.composed``), oldest
first. The walk stops at a file nothing made (an upload), at a job record that is gone
(retention, ``DELETE /v1/jobs``), or after ``MAX_CHAIN`` steps: then 422
``invalid_params`` on ``relative_to``.

The maps live in the job records, not in the media: a chain stays known after its files
are deleted, as long as the jobs are kept.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode, FieldCode, FieldError, invalid_params, not_found
from specivo_speech.core import timemap
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files, jobs
from specivo_speech.store.rows import JobRow

# The most steps (earlier conversions and edits) a composed map goes back.
MAX_CHAIN = 32
_MADE_BY_A_JOB = ("converted", "edited")


def _map_of(job: JobRow) -> dict[str, Any] | None:
    found = (job.result or {}).get("time_map")
    return found if isinstance(found, dict) else None


def _edit(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> tuple[JobRow, dict[str, Any]]:
    job = jobs.get(conn, tenant, job_id)
    if job is None or job.type != "edit":
        raise not_found("edit")
    if job.status in ("queued", "running"):
        raise ApiError(409, ErrorCode.JOB_ACTIVE, "The edit is queued or running; its time map comes when it succeeds.")
    mapped = _map_of(job)
    if mapped is None:
        raise not_found("time map")  # the edit failed or was cancelled: it wrote nothing
    return job, mapped


def _earlier(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> tuple[uuid.UUID, dict[str, Any]] | None:
    """The file ``file_id`` was made from, and the map of the job that made it; None when
    no known job made it."""
    file = files.get(conn, tenant, file_id)
    if file is None or file.derived_from_id is None or file.role not in _MADE_BY_A_JOB:
        return None
    job = jobs.producer(conn, tenant, file_id, file.derived_from_id)
    mapped = _map_of(job) if job is not None else None
    return (file.derived_from_id, mapped) if mapped is not None else None


def _unknown_origin() -> ApiError:
    message = "Not a file this edit's input was made from by conversions and edits the service still has a record of."
    return invalid_params(
        [FieldError(location="query", field="relative_to", code=FieldCode.INVALID_VALUE, message=message)]
    )


def _chain(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, relative_to: uuid.UUID | None) -> dict[str, Any]:
    job, mapped = _edit(conn, tenant, job_id)
    if relative_to is None or relative_to == job.input_file_id:
        return mapped
    maps, at = [mapped], job.input_file_id
    for _ in range(MAX_CHAIN):
        step = _earlier(conn, tenant, at) if at is not None else None
        if step is None:
            break
        at, earlier = step
        maps.insert(0, earlier)
        if at == relative_to:
            return timemap.composed(maps)
    raise _unknown_origin()


async def time_map(tenant: TenantContext, job_id: uuid.UUID, relative_to: uuid.UUID | None) -> dict[str, Any]:
    async with abegin(tenant) as conn:
        return await conn.run_sync(_chain, tenant, job_id, relative_to)
