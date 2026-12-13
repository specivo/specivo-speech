"""Jobs: read, list, cancel, retry, delete, history."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import replace

from sqlalchemy import Connection

from specivo_speech.api.v1 import paging
from specivo_speech.api.v1.errors import ApiError, ErrorCode, bad_request, not_found
from specivo_speech.api.v1.render import job_event, job_resource, transcript_ids
from specivo_speech.api.v1.schemas.jobs import (
    JobEventList,
    JobEventQuery,
    JobList,
    JobListQuery,
    JobResource,
    JobStatus,
)
from specivo_speech.api.v1.services import admission, audit_trail, reservations
from specivo_speech.api.v1.services.creates import Answer, job_location
from specivo_speech.api.v1.services.files import remove_blobs
from specivo_speech.blob.base import BlobStore
from specivo_speech.core.audio_header import Header
from specivo_speech.core.errors import FileInUse
from specivo_speech.core.ids import time_bound
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.queue.failures import job_cancelled
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import deletions, files, job_events, jobs, transcripts
from specivo_speech.store.repos.audit import Action
from specivo_speech.store.repos.expiry import GoneJob
from specivo_speech.store.repos.jobs import ScanBounds, ScannedJob
from specivo_speech.store.rows import JobRow

_OPEN = (JobStatus.QUEUED, JobStatus.RUNNING)


def _found(job: JobRow | None) -> JobRow:
    if job is None:
        raise not_found("job")
    return job


async def get(tenant: TenantContext, job_id: uuid.UUID) -> JobResource:
    async with abegin(tenant) as conn:
        job = _found(await conn.run_sync(jobs.get, tenant, job_id))
        expiries = await conn.run_sync(transcripts.expiries, tenant, transcript_ids([job]))
    return job_resource(job, expiries)


# -- list --------------------------------------------------------------------------


def _bounds(query: JobListQuery, before: uuid.UUID | None) -> ScanBounds:
    upper = before
    if query.created_before is not None:
        limit = time_bound(query.created_before, after=False)
        upper = limit if upper is None else min(upper, limit)
    lower = time_bound(query.created_after, after=True) if query.created_after is not None else None
    return ScanBounds(before=upper, after=lower, client_ref=query.client_ref, open_only=query.status in _OPEN)


def _matches(query: JobListQuery) -> Callable[[ScannedJob], bool]:
    def matches(row: ScannedJob) -> bool:
        if query.type is not None and row.type != query.type:
            return False
        return query.status is None or row.status == query.status

    return matches


async def list_jobs(tenant: TenantContext, query: JobListQuery, settings: Settings) -> JobList:
    """Newest first. With ``type`` or ``status`` a page reads at most ``LIST_SCAN_BUDGET``
    rows and may be short (see ``api.v1.paging``)."""
    filters = paging.digest(query.model_dump(mode="json", exclude={"limit", "cursor"}))
    bounds = _bounds(query, paging.decode_id(query.cursor, filters))
    filtered = query.type is not None or query.status is not None
    budget = max(query.limit + 1, settings.list_scan_budget) if filtered else query.limit + 1
    async with abegin(tenant) as conn:
        scanned = await conn.run_sync(jobs.scan, tenant, bounds, budget)
        page = paging.select_page(scanned, limit=query.limit, read=budget, matches=_matches(query), key=lambda r: r.id)
        rows = await conn.run_sync(jobs.get_many, tenant, [r.id for r in page.rows])
        expiries = await conn.run_sync(transcripts.expiries, tenant, transcript_ids(rows))
    cursor = paging.encode(page.next_position, filters) if page.next_position else None
    return JobList(data=[job_resource(r, expiries) for r in rows], next_cursor=cursor)


# -- cancel and retry --------------------------------------------------------------


def _cancel(conn: Connection, tenant: TenantContext, job_id: uuid.UUID) -> tuple[int, JobRow]:
    found = jobs.cancel(conn, tenant, job_id)
    if found is None:
        raise not_found("job")
    outcome, job = found
    if outcome == "finished":
        raise ApiError(409, ErrorCode.JOB_NOT_CANCELLABLE, f"The job has {job.status}; it cannot be cancelled.")
    if outcome == "cancelled":
        job_cancelled(conn, tenant, job_id, "api")
    elif outcome == "requested":  # once: asking again changes nothing and records nothing
        job_events.add(conn, tenant, job_id, "cancel_requested", {"source": "api"})
    return (202 if outcome in ("requested", "requested_before") else 200), job


async def cancel(tenant: TenantContext, job_id: uuid.UUID) -> Answer:
    """A queued job ends now (200); a running one is asked to stop (202); a cancelled one
    answers 200 again; a finished one is 409."""
    async with abegin(tenant) as conn:
        status, job = await conn.run_sync(_cancel, tenant, job_id)
    return Answer(status, job_resource(job), job_location(job.id))


def _retry(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, settings: Settings, header: Header | None
) -> JobRow:
    admission.lock_tenant(conn, tenant)  # tenant, then job and file: the order every submit locks in
    job = _found(jobs.get(conn, tenant, job_id, lock="update"))
    if job.status != JobStatus.FAILED:
        raise ApiError(409, ErrorCode.JOB_NOT_RETRYABLE, f"Only a failed job can be retried; this one is {job.status}.")
    # FOR SHARE: the file cannot be deleted between this check and the job's requeue.
    source = files.get(conn, tenant, job.input_file_id, lock="share") if job.input_file_id else None
    if source is None or source.status != "ready":
        raise ApiError(409, ErrorCode.JOB_NOT_RETRYABLE, "The job's input file is no longer available.")
    admission.admit(conn, tenant, settings, pools=(job.pool,), audio_ms=job.audio_ms)
    # A conversion or an edit reserves its outputs again, by what is known of the file now.
    estimate = reservations.of_job(job, reservations.Input(source, header, settings).source)
    reserved = admission.reserve_output(conn, tenant, settings, estimate) if estimate else None
    previous = {"attempts": job.attempts, "error_code": (job.error or {}).get("code")}
    retried = jobs.retry(conn, tenant, job_id, reserved)
    if retried is None:  # changed meanwhile
        raise ApiError(409, ErrorCode.JOB_NOT_RETRYABLE, "The job is no longer failed.")
    job_events.add(conn, tenant, job_id, "retried", {"source": "api", **previous})
    return retried


async def retry(tenant: TenantContext, job_id: uuid.UUID, settings: Settings, store: BlobStore) -> Answer:
    async with abegin(tenant) as conn:
        job = _found(await conn.run_sync(jobs.get, tenant, job_id))
    reserves = job.input_file_id is not None and reservations.writes_files(job)
    header = await reservations.peek(store, tenant, job.input_file_id) if reserves else None
    async with abegin(tenant) as conn:
        job = await conn.run_sync(_retry, tenant, job_id, settings, header)
    return Answer(200, job_resource(job), job_location(job.id))


# -- delete ------------------------------------------------------------------------


def _output_ids(job: JobRow) -> list[uuid.UUID]:
    """The files a job wrote (a conversion's or an edit's ``result.output_file_ids``)."""
    found = (job.result or {}).get("output_file_ids") or []
    return [uuid.UUID(str(file_id)) for file_id in found]


_OUTPUT_ROLES = ("converted", "edited")


def _outputs(conn: Connection, tenant: TenantContext, job: JobRow) -> list[uuid.UUID]:
    """The job's live outputs: files of an output role made from the job's input (never
    the input, nor a file of another job's source)."""
    found = files.get_many(conn, tenant, _output_ids(job))
    return [
        f.id
        for f in found
        if f.status != "deleted" and f.role in _OUTPUT_ROLES and f.derived_from_id == job.input_file_id
    ]


def _delete(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, key_id: uuid.UUID | None
) -> tuple[deletions.Deletion, deletions.Deletion]:
    """(its transcript's deletion, its outputs' deletion with the receipt the caller gets)."""
    job = _found(jobs.get(conn, tenant, job_id, lock="update"))
    if job.status in _OPEN:
        raise ApiError(409, ErrorCode.JOB_ACTIVE, "The job is queued or running; cancel it first.")
    asked = deletions.Asked("job_delete", key_id=key_id, job_id=job_id)
    try:
        deletion = deletions.delete_files(conn, tenant, _outputs(conn, tenant, job), asked)
    except FileInUse:
        message = "A queued or running job reads an output of this job; cancel it first."
        raise ApiError(409, ErrorCode.FILE_IN_USE, message) from None
    transcript = deletions.delete_transcripts(conn, tenant, transcript_ids([job]), asked)
    if not jobs.delete(conn, tenant, job_id):  # conditional on status: never an open job
        raise ApiError(409, ErrorCode.JOB_ACTIVE, "The job is queued or running; cancel it first.")
    gone, by_api = [GoneJob(job_id, job.webhook_endpoint_id)], deletions.Asked("api", key_id=key_id)
    if deletion.receipt_id is None:  # no outputs went with it: the job's own receipt
        deletion = replace(deletion, receipt_id=deletions.record_jobs(conn, tenant, gone, by_api))
    else:
        deletions.announce_jobs(conn, tenant, gone, by_api, deletion.receipt_id)
    audit_trail.record(
        conn, Action.JOB_DELETED, tenant, ("job", job_id), receipt_id=deletion.receipt_id, files=len(deletion.file_ids)
    )
    return transcript, deletion


async def delete(
    tenant: TenantContext, job_id: uuid.UUID, store: BlobStore, key_id: uuid.UUID | None = None
) -> uuid.UUID | None:
    """The job, its events, its transcript and its output files go; the input file stays
    (a resource of its own). The receipt: of the outputs' deletion, or else of the job's; the
    transcript has its own."""
    async with abegin(tenant) as conn:
        transcript, deletion = await conn.run_sync(_delete, tenant, job_id, key_id)
    await remove_blobs(tenant, store, transcript)
    await remove_blobs(tenant, store, deletion)
    return deletion.receipt_id


# -- history -----------------------------------------------------------------------


async def events(tenant: TenantContext, job_id: uuid.UUID, query: JobEventQuery) -> JobEventList:
    filters = paging.digest({"job_id": str(job_id)})
    if query.cursor is not None and query.after_id is not None:
        raise bad_request("Pass either cursor or after_id, not both.")
    after = paging.decode_int(query.cursor, filters) if query.cursor else query.after_id
    async with abegin(tenant) as conn:
        _found(await conn.run_sync(jobs.get, tenant, job_id))
        rows = await conn.run_sync(job_events.page_for_job, tenant, job_id, after_id=after, limit=query.limit + 1)
    page, more = rows[: query.limit], len(rows) > query.limit
    cursor = paging.encode(page[-1].id, filters) if more else None
    return JobEventList(data=[job_event(r) for r in page], next_cursor=cursor)
