"""The shared steps of the two creates: idempotency, storing an upload, the answer."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.tenant_slots import TenantSlots
from specivo_speech.api.upload_limits import MULTIPART_OVERHEAD, busy
from specivo_speech.api.v1.errors import ApiError, ErrorCode, not_found
from specivo_speech.api.v1.idempotency import PENDING_HASH, IdempotentCreate, Superseded, in_progress, judge
from specivo_speech.api.v1.render import file_resource, job_resource, transcript_ids
from specivo_speech.api.v1.schemas.files import FileResource
from specivo_speech.api.v1.schemas.jobs import JobResource
from specivo_speech.api.v1.services.forms import FormReader, room_on_disk
from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import TenantBlobs, TooLarge
from specivo_speech.core import metrics
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin, commit_outcome_unknown
from specivo_speech.store.repos import files, jobs, transcripts, url_fetches
from specivo_speech.store.repos.idempotency import IdempotencyRow
from specivo_speech.store.rows import JobRow

log = logging.getLogger("api.creates")

FILE = "file"
JOB = "job"


@dataclass(frozen=True)
class Answer:
    """A 2xx answer with a resource: its status, ``Location`` and whether it is a replay."""

    status: int
    resource: FileResource | JobResource
    location: str
    replayed: bool = False

    def response(self) -> JSONResponse:
        headers = {"Location": self.location}
        if self.replayed:
            headers["Idempotency-Replayed"] = "true"
        return JSONResponse(self.resource.model_dump(mode="json"), status_code=self.status, headers=headers)


def file_location(file_id: uuid.UUID) -> str:
    return f"/v1/files/{file_id}"


def job_location(job_id: uuid.UUID) -> str:
    return f"/v1/jobs/{job_id}"


def job_created(job: JobRow) -> Answer:
    """The answer to the request that created ``job``, once its transaction is committed; the
    job counts in ``speech_jobs_submitted_total`` here, so one rolled back never does."""
    metrics.JOBS_SUBMITTED.labels(metrics.label(job.type), metrics.label(job.pool)).inc()
    return Answer(202, job_resource(job), job_location(job.id))


async def idempotent(
    idem: IdempotentCreate,
    *,
    known_hash: str | None,
    fingerprint_body: Callable[[], Awaitable[str]],
    create: Callable[[], Awaitable[Answer]],
) -> Answer:
    """Claim the key, create under its lock, answer; or replay, or 409 (see ``api.v1.idempotency``).

    ``known_hash``: the fingerprint when it is known before the body is received (JSON);
    otherwise ``fingerprint_body()`` reads the body to compare with a completed key.
    """
    held = await idem.claim(known_hash or PENDING_HASH)
    if held is not None:
        if held.state != "completed":
            # An upload's body is not read yet: close the connection rather than receive it.
            raise in_progress(close=known_hash is None)
        request_hash = known_hash or await fingerprint_body()
        return await replay(idem.tenant, judge(held, request_hash))
    try:
        async with idem.renewing():
            return await create()
    except Superseded as superseded:
        row = await idem.current()
        if row is None:  # released by the request that took it over: try again later
            raise in_progress() from None
        return await replay(idem.tenant, judge(row, superseded.request_hash))
    except BaseException:
        await idem.release()
        raise


async def replay(tenant: TenantContext, row: IdempotencyRow) -> Answer:
    """The first request's answer, with the resource as it is now."""
    assert row.resource_id is not None and row.response_status is not None
    async with abegin(tenant) as conn:
        if row.resource_type == FILE:
            file = await conn.run_sync(files.get, tenant, row.resource_id)
            if file is None:
                raise not_found("file")
            fetch = (await conn.run_sync(url_fetches.states, tenant, [file.id])).get(file.id)
            return Answer(row.response_status, file_resource(file, fetch), file_location(file.id), replayed=True)
        job = await conn.run_sync(jobs.get, tenant, row.resource_id)
        if job is None:
            raise not_found("job")
        expiries = await conn.run_sync(transcripts.expiries, tenant, transcript_ids([job]))
    return Answer(row.response_status, job_resource(job, expiries), job_location(job.id), replayed=True)


# -- multipart uploads ----------------------------------------------------------------


def upload_body_limit(settings: Settings) -> int:
    """The largest multipart body: the file plus the form's boundaries and small parts."""
    return settings.max_upload_bytes + MULTIPART_OVERHEAD


# Uploads in progress per tenant (``MAX_CONCURRENT_UPLOADS_PER_TENANT``); one more is 503 ``busy``.
TENANT_UPLOADS = TenantSlots(busy)


class MultipartCreate(Protocol):
    @property
    def tenant(self) -> TenantContext: ...

    @property
    def reader(self) -> FormReader: ...

    async def fingerprint_body(self) -> str: ...

    async def create(self) -> Answer: ...


async def create_from_upload(idem: IdempotentCreate, work: MultipartCreate) -> Answer:
    """A create from a multipart body: within the tenant's upload slots, the body read once
    and freed after."""
    async with TENANT_UPLOADS.slot(work.tenant, idem.settings.tenant_upload_slots()):
        try:
            return await idempotent(idem, known_hash=None, fingerprint_body=work.fingerprint_body, create=work.create)
        finally:
            await work.reader.close()


@dataclass(frozen=True)
class StoredUpload:
    file_id: uuid.UUID
    key: str
    size: int
    sha256: str


async def store_upload(blobs: TenantBlobs, upload: UploadFile, max_bytes: int) -> StoredUpload:
    """Write the spooled upload to the blob store (size limit and checksum on the way)."""
    file_id = new_id()
    key = blob_keys.file_content(blobs.tenant, file_id)
    upload.file.seek(0)
    try:
        with room_on_disk():
            stored = await blob_io(blobs.put, key, upload.file, max_bytes=max_bytes)
    except TooLarge:
        raise ApiError(413, ErrorCode.TOO_LARGE, f"The file is larger than {max_bytes} bytes.") from None
    return StoredUpload(file_id=file_id, key=key, size=stored.size, sha256=stored.sha256)


async def discard_upload(blobs: TenantBlobs, stored: StoredUpload, error: BaseException) -> None:
    """After a failed insert: remove the content, unless the commit may have happened."""
    if commit_outcome_unknown(error):
        log.warning("Upload %s: the connection broke while committing; content kept", stored.file_id)
        return
    try:
        await blob_io(blobs.delete, stored.key)
    except Exception as exc:
        # An orphan; the blob sweep removes it.
        log.warning("Could not remove the content of upload %s: %s", stored.file_id, safe_error(exc))
