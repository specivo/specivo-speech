"""What is known of a job's input at submit: its length, which the audio limits count (every
job), and the size of the outputs a conversion or an edit reserves.

From the file's probe when a media worker had it before. Until then from the header of a
WAV, AIFF or FLAC file, recognised by content (``core.audio_header``): ``peek`` reads the
first bytes of the stored file, ``peek_upload`` those of an upload still at hand, before the
transaction that queues the job (a file's content never changes). Anything else counts as its
size at ``ADMISSION_AUDIO_KBPS``, which is a guess (``core.output_sizes``). The media worker
estimates again with its own probe.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.v1.services import admission
from specivo_speech.blob.base import BlobStore, TenantBlobs
from specivo_speech.core import audio_header, conversions, edits, output_sizes, pools
from specivo_speech.core.audio_header import Header
from specivo_speech.core.output_sizes import Estimate, Source
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files
from specivo_speech.store.rows import FileRow, JobRow

log = logging.getLogger("api.reservations")


def _read_head(blobs: TenantBlobs, key: str) -> bytes:
    head = b""
    with blobs.open(key) as stream:
        while len(head) < audio_header.HEAD_BYTES and (data := stream.read(audio_header.HEAD_BYTES - len(head))):
            head += data
    return head


async def peek(store: BlobStore, tenant: TenantContext, file_id: uuid.UUID) -> Header | None:
    """The header of a file nobody probed yet; None when it was probed, has none, is not the
    tenant's or cannot be read (the submit itself then says what is wrong with it)."""
    async with abegin(tenant) as conn:
        file = await conn.run_sync(files.get, tenant, file_id)
    if file is None or file.media or file.status != "ready" or not file.blob_key:
        return None
    try:
        head = await blob_io(_read_head, store.for_tenant(tenant), file.blob_key)
    except Exception as exc:
        log.warning("The header of file %s was not read: %s", file.id, type(exc).__name__)
        return None
    return audio_header.parse(head, file.bytes or 0)


def _spooled_head(upload: BinaryIO) -> bytes:
    upload.seek(0)
    return upload.read(audio_header.HEAD_BYTES)


async def peek_upload(upload: BinaryIO, size: int) -> Header | None:
    """The header of an upload of ``size`` bytes, from its spooled copy."""
    return audio_header.parse(await blob_io(_spooled_head, upload), size)


@dataclass(frozen=True)
class Input:
    """A job's input as known at submit."""

    file: FileRow
    header: Header | None
    settings: Settings

    @property
    def audio_ms(self) -> int | None:
        """Its length (``jobs.audio_ms`` until the worker's probe)."""
        if self.header is None or self.file.media:
            return admission.estimated_audio_ms(self.file, self.settings)
        return min(self.header.duration_ms, int(self.settings.media_max_duration_secs * 1000))

    @property
    def source(self) -> Source:
        media = self.file.media or (self.header.media() if self.header else None)
        return Source(self.audio_ms, self.file.bytes, media)


def _of_conversion(request: dict, source: Source) -> Estimate:
    return output_sizes.conversion(conversions.parse(request), source)


def _of_edit(request: dict, source: Source) -> Estimate:
    return output_sizes.edit(edits.parse(request), source)


# How a stored request (``jobs.request[type]``) is read, by job type.
_STORED: dict[str, Callable[[dict, Source], Estimate]] = {pools.CONVERSION: _of_conversion, pools.EDIT: _of_edit}


def writes_files(job: JobRow) -> bool:
    """A conversion or an edit: it reserves storage for its outputs."""
    return job.type in _STORED


def of_job(job: JobRow, source: Source) -> Estimate | None:
    """What a stored job's outputs are expected to take (a retry); None: it writes none.
    A request this version cannot read keeps what it reserved (the worker refuses it)."""
    estimate = _STORED.get(job.type)
    if estimate is None:
        return None
    try:
        return estimate(dict(job.request.get(job.type) or {}), source)
    except (conversions.InvalidOptions, edits.InvalidEdit):
        return Estimate(job.reserved_bytes or 0)
