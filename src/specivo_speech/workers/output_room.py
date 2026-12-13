"""Room for a conversion's or an edit's outputs, once the input is probed. Added in 0.4.0.

The submit reserved what the outputs were expected to take (``jobs.reserved_bytes``), from
the file's header or only its size. The worker's probe knows the length, the channels and the
codec, so before the tool runs, in one transaction with the tenant's row locked (tenant, then
job, then file: the order every submit and retry locks in):

- the job's reservation becomes the estimate of the probe, and its audio length
  (``jobs.audio_ms``, which the tenant's and the pool's limits count) the probe's;
- when that is more than was reserved and no longer fits in ``storage_gb``, the job fails
  with ``quota_exceeded`` before anything is written, and the input keeps its probe, so the next
  submit or retry is refused at once. What was admitted is never refused here
  for less: a quota lowered meanwhile stops the next submit, not this job.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Connection

from specivo_speech.core import quotas
from specivo_speech.core.errors import MediaRefused
from specivo_speech.core.output_sizes import Source
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.convert import exact_duration
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import MediaInfo
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, files, jobs, tenants
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.steps import LostClaim

_GB = 1_000_000_000


@dataclass(frozen=True)
class OutputRoom:
    """Called with the input's probe (``probed`` of ``media.policy.Hooks``).
    ``estimate``: the size of the job's outputs (``core.output_sizes``)."""

    job: JobRow
    worker_id: uuid.UUID
    file: FileRow
    policy: MediaPolicy
    estimate: Callable[[Source], int]
    stream: int = 0

    def __call__(self, info: MediaInfo) -> None:
        if info.duration_ms is None:
            return  # no better than what the submit knew
        # No longer than the tools are given time for: a header can claim any length.
        most_ms = int(self.policy.budget_secs(info, self.file.bytes or 0, self.stream) * 1000)
        believed = info.duration_ms <= most_ms
        length_ms = min(info.duration_ms, most_ms)
        needed = self.estimate(Source(length_ms, self.file.bytes, info.to_json()))
        tenant = TenantContext(self.job.tenant_id)
        with begin(tenant) as conn:
            fits = self._fits(conn, tenant, needed)
            if fits and not jobs.set_reserved_bytes(
                conn, tenant, self.job.id, worker_id=self.worker_id, reserved_bytes=needed
            ):
                raise LostClaim(str(self.job.id))
            if fits:
                jobs.set_audio_ms(conn, tenant, self.job.id, worker_id=self.worker_id, audio_ms=length_ms)
            if not fits and believed and self.file.media is None and exact_duration(info):
                files.set_media(conn, tenant, self.file.id, info.to_json())
        if not fits:  # after the commit: the probe is kept
            raise MediaRefused("quota_exceeded", "the outputs do not fit in the storage quota")

    def _fits(self, conn: Connection, tenant: TenantContext, needed: int) -> bool:
        own = tenants.get_own(conn, tenant, lock=True)
        reserved = self.job.reserved_bytes or 0
        limit_gb = quotas.limit(own.quotas if own else None, quotas.STORAGE_GB, self.policy)
        if not limit_gb or needed <= reserved:
            return True
        return consumption.storage(conn, tenant).total - reserved + needed <= limit_gb * _GB
