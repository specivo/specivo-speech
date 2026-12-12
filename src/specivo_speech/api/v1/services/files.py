"""Files: upload, read, list, download, delete."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from pydantic import Field, TypeAdapter
from sqlalchemy import Connection

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.blobs import chunks as blob_chunks
from specivo_speech.api.v1 import paging
from specivo_speech.api.v1.errors import ApiError, ErrorCode, not_found, retry_later
from specivo_speech.api.v1.idempotency import IdempotentCreate, fingerprint
from specivo_speech.api.v1.render import file_resource
from specivo_speech.api.v1.schemas.common import ClientRef, Metadata, RequestModel
from specivo_speech.api.v1.schemas.files import FileList, FileListQuery, FileName, FileResource, FileStatus
from specivo_speech.api.v1.services import admission, audit_trail, forms, retention, url_fetch
from specivo_speech.api.v1.services.creates import (
    FILE,
    Answer,
    StoredUpload,
    create_from_upload,
    discard_upload,
    file_location,
    store_upload,
    upload_body_limit,
)
from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core.errors import FileInUse
from specivo_speech.core.retention import SourceExpiry, source_expiry
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import deletions, files, url_fetches
from specivo_speech.store.repos.audit import Action
from specivo_speech.store.repos.idempotency import Created
from specivo_speech.store.rows import FileRow

OPERATION = "files.create"
UPLOAD_PARTS = ("filename", "client_ref", "metadata", "ttl_seconds", "notify_before_expiry")
METADATA = TypeAdapter(Metadata)
# ``ttl_seconds`` of an upload (added in 0.2.0); the deployment's cap applies as well.
TTL_MIN_SECS = 60
TTL_MAX_SECS = 36500 * 86400
# How long a presigned download URL is valid.
PRESIGN_SECS = 900


class UploadFields(RequestModel):
    filename: FileName | None = None
    client_ref: ClientRef | None = None
    metadata: str | None = None
    ttl_seconds: int | None = Field(default=None, ge=TTL_MIN_SECS, le=TTL_MAX_SECS)
    notify_before_expiry: bool = True


_LATER_FIELDS = {"ttl_seconds": None, "notify_before_expiry": True}


@dataclass(frozen=True)
class FileFields:
    filename: str | None
    client_ref: str | None
    metadata: dict[str, Any] | None
    ttl_seconds: int | None = None
    notify_before_expiry: bool = True

    def fingerprint(self, size: int, sha256: str) -> str:
        # The fields added after the first release only when they are used: a request without
        # them has the fingerprint it always had.
        unused = {name for name, default in _LATER_FIELDS.items() if getattr(self, name) is default}
        fields = {k: v for k, v in self.__dict__.items() if k not in unused}
        return fingerprint(OPERATION, {**fields, "bytes": size, "sha256": sha256})


def file_fields(texts: dict[str, str]) -> FileFields:
    fields = forms.form_fields(UploadFields, texts)
    metadata = forms.json_part(fields.metadata, METADATA, "metadata")
    return FileFields(fields.filename, fields.client_ref, metadata, fields.ttl_seconds, fields.notify_before_expiry)


# -- create ------------------------------------------------------------------------


@dataclass
class _Create:
    request: Request
    settings: Settings
    blobs: TenantBlobs
    idem: IdempotentCreate
    reader: forms.FormReader

    @property
    def tenant(self) -> TenantContext:
        return self.blobs.tenant

    async def fingerprint_body(self) -> str:
        upload = await self.reader.read()
        fields = file_fields(upload.texts)
        size, sha256 = await blob_io(forms.content_digest, upload.file)
        return fields.fingerprint(size, sha256)

    async def create(self) -> Answer:
        tenant = self.blobs.tenant
        async with abegin(tenant) as conn:  # a tenant at its storage quota: before the body is read
            await conn.run_sync(admission.check_storage, tenant, self.settings, 1)
        upload = await self.reader.read()
        fields = file_fields(upload.texts)
        retention.check_ttl(self.settings, fields.ttl_seconds)
        stored = await store_upload(self.blobs, upload.file, self.settings.max_upload_bytes)
        request_hash = fields.fingerprint(stored.size, stored.sha256)
        try:
            async with abegin(tenant) as conn:
                row = await conn.run_sync(self._insert, tenant, stored, fields, request_hash)
        except BaseException as exc:
            await discard_upload(self.blobs, stored, exc)
            raise
        return Answer(201, file_resource(row), file_location(row.id))

    def _insert(
        self, conn: Connection, tenant: TenantContext, stored: StoredUpload, fields: FileFields, request_hash: str
    ) -> FileRow:
        admission.check_storage(conn, tenant, self.settings, stored.size)
        own = retention.periods(conn, tenant, self.settings)
        row = files.create(conn, tenant, new_file(stored, fields, source_expiry(own, fields.ttl_seconds)))
        self.idem.complete(conn, Created(FILE, row.id, 201, request_hash))
        return row


def new_file(stored: StoredUpload, fields: FileFields, expiry: SourceExpiry) -> files.NewFile:
    return files.NewFile(
        id=stored.file_id,
        blob_key=stored.key,
        size=stored.size,
        sha256=stored.sha256,
        filename=fields.filename,
        client_ref=fields.client_ref,
        metadata=fields.metadata,
        keep_secs=expiry.keep_secs,
        after_use=expiry.after_use,
        notify_before_expiry=fields.notify_before_expiry,
    )


async def create(
    request: Request, tenant: TenantContext, settings: Settings, store: BlobStore, key: str | None
) -> Answer:
    idem = IdempotentCreate(tenant, OPERATION, key, settings)
    await idem.precheck()
    media = forms.media_type(request)
    if media == forms.JSON:
        return await url_fetch.create(request, tenant, settings, idem)
    if media != forms.MULTIPART:
        raise forms.unsupported({forms.MULTIPART, forms.JSON})
    reader = forms.FormReader(request, UPLOAD_PARTS, upload_body_limit(settings))
    return await create_from_upload(idem, _Create(request, settings, store.for_tenant(tenant), idem, reader))


# -- read --------------------------------------------------------------------------


async def get(tenant: TenantContext, file_id: uuid.UUID) -> FileResource:
    async with abegin(tenant) as conn:
        row = await conn.run_sync(files.get, tenant, file_id)
        fetches = await conn.run_sync(url_fetches.states, tenant, [file_id]) if row is not None else {}
    if row is None:
        raise not_found("file")
    return file_resource(row, fetches.get(row.id))


def _matches(query: FileListQuery) -> Callable[[files.ScannedFile], bool]:
    def matches(row: files.ScannedFile) -> bool:
        if query.role is not None and row.role != query.role:
            return False
        if query.status is not None:
            return row.status == query.status
        return row.status != FileStatus.DELETED

    return matches


async def list_files(tenant: TenantContext, query: FileListQuery, settings: Settings) -> FileList:
    filters = paging.digest(query.model_dump(mode="json", exclude={"limit", "cursor"}))
    before = paging.decode_id(query.cursor, filters)
    # Without role or status the default (everything but deleted) still needs a filter.
    budget = max(query.limit + 1, settings.list_scan_budget)
    async with abegin(tenant) as conn:
        scanned = await conn.run_sync(files.scan, tenant, before=before, client_ref=query.client_ref, budget=budget)
        page = paging.select_page(scanned, limit=query.limit, read=budget, matches=_matches(query), key=lambda r: r.id)
        rows = await conn.run_sync(files.get_many, tenant, [r.id for r in page.rows])
        fetches = await conn.run_sync(url_fetches.states, tenant, [r.id for r in rows])
    cursor = paging.encode(page.next_position, filters) if page.next_position else None
    return FileList(data=[file_resource(r, fetches.get(r.id)) for r in rows], next_cursor=cursor)


# -- content -----------------------------------------------------------------------


def readable(row: FileRow | None) -> FileRow:
    """The file, when its content can be read (downloaded or transcribed); else 404 or 409."""
    if row is None:
        raise not_found("file")
    if row.status == FileStatus.PENDING:
        raise retry_later(409, ErrorCode.FILE_NOT_READY, "The file is still being received.")
    if row.status == FileStatus.FAILED:
        raise ApiError(409, ErrorCode.FILE_FAILED, "The file could not be stored or read.")
    if row.status == FileStatus.DELETED or not row.blob_key:
        raise ApiError(409, ErrorCode.FILE_DELETED, "The file's content was deleted.")
    if expired(row):
        raise ApiError(409, ErrorCode.FILE_DELETED, "The file has expired; its content is being deleted.")
    return row


def expired(row: FileRow) -> bool:
    """A file with a fixed expiry (``ttl_seconds``) that has passed: no new job and no
    download may keep it alive until the sweep deletes it. An upload kept "after use"
    is not: a new job is a use, and moves its expiry on (added in 0.2.0). Judged on the
    database's clock when the row was read (``FileRow.expired``), as the sweep judges it."""
    return row.expired and row.keep_after_use_secs is None


@dataclass(frozen=True)
class Content:
    """The content to send: a presigned URL to redirect to, or a stream."""

    file: FileRow
    redirect_to: str | None = None
    chunks: AsyncIterator[bytes] | None = None


async def content(tenant: TenantContext, file_id: uuid.UUID, store: BlobStore, redirect: bool) -> Content:
    async with abegin(tenant) as conn:
        row = readable(await conn.run_sync(files.get, tenant, file_id))
    blobs = store.for_tenant(tenant)
    key = row.blob_key or ""
    if redirect:
        url = await blob_io(blobs.presign_get, key, PRESIGN_SECS, str(row.id))
        if url is not None:
            return Content(row, redirect_to=url)
    return Content(row, chunks=_stream(blobs, key))


async def _stream(blobs: TenantBlobs, key: str) -> AsyncIterator[bytes]:
    """The blob's bytes, opened only when the response starts sending (a response that is
    never sent leaves nothing open)."""
    stream = await blob_io(blobs.open, key)
    async for chunk in blob_chunks(stream):
        yield chunk


# -- delete ------------------------------------------------------------------------


def _delete(
    conn: Connection, tenant: TenantContext, file_id: uuid.UUID, key_id: uuid.UUID | None = None
) -> deletions.Deletion:
    """Mark the file, and what holds the same audio (its recognition audio and
    conversions), deleted with a receipt; 404 when unknown, 409 ``file_in_use``."""
    if files.get(conn, tenant, file_id) is None:
        raise not_found("file")
    try:
        deletion = deletions.delete_files(conn, tenant, [file_id], deletions.Asked("api", key_id=key_id))
    except FileInUse:
        raise ApiError(
            409, ErrorCode.FILE_IN_USE, "A queued or running job reads this file; cancel it first."
        ) from None
    if deletion.receipt_id is not None:
        audit_trail.record(
            conn,
            Action.FILE_DELETED,
            tenant,
            ("file", file_id),
            receipt_id=deletion.receipt_id,
            files=len(deletion.file_ids),
        )
    return deletion


async def remove_blobs(tenant: TenantContext, store: BlobStore, deletion: deletions.Deletion) -> None:
    """Remove a deletion's blobs, then record on its receipt how many went. A blob left
    behind belongs to no live file: the blob sweep removes it later."""
    removed = await blob_io(store.for_tenant(tenant).remove, deletion.keys)
    if deletion.receipt_id is not None:
        async with abegin(tenant) as conn:
            await conn.run_sync(deletions.complete, tenant, deletion.receipt_id, removed)


async def delete(
    tenant: TenantContext, file_id: uuid.UUID, store: BlobStore, key_id: uuid.UUID | None = None
) -> uuid.UUID | None:
    """Delete the file and what goes with it; the receipt's id (None: it was deleted
    already)."""
    async with abegin(tenant) as conn:
        deletion = await conn.run_sync(_delete, tenant, file_id, key_id)
    await remove_blobs(tenant, store, deletion)
    return deletion.receipt_id
