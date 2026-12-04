"""The blob sweep: blobs without a row are deleted, rows without a blob are reported.

The database row is the truth. A blob is stored before its row is committed, so a
young blob without a row may be an upload in flight: only blobs older than the grace
period (``BLOB_ORPHAN_GRACE_SECS``, 24 h) are orphans. They come from:

- rows deleted by a cascade (a job's ``transcripts`` rows go with the job, and nothing
  else deletes their blobs), a tenant purge, a retention sweep;
- a delete whose blob removal failed after the row was gone (the API and the worker
  only log that);
- an upload whose row was never written (a crash between blob and row).

What counts as wanted, per key kind (``blob.keys.parse``):

- ``files/<id>/content``: the file row exists, names this key, and is not ``deleted``;
- ``transcripts/<id>.json``: the transcript row exists and names this key;
- ``work/<job_id>/...``: the job is still queued or running.

A key the layout does not make is counted and logged, never deleted. Rows whose blob is
missing (a ``ready`` file, a transcript) are logged with their ids and counted; no row
is changed: the worker already fails a job whose source is missing with
``source_missing``, and the transcript row has no state that could say it.

Each run is bounded: at most ``batch`` blobs are listed (continuing after the last key
of the previous run, from the start once the listing is through), and at most ``batch``
file rows and ``batch`` transcript rows are checked (continuing by id the same way).
Listing is across tenants; every read and delete after it is per tenant (its own
transaction, the store bound to the tenant). An error skips one tenant's batch or one
item until the next run. Writes that never completed (``.tmp`` files, open multipart
uploads) older than the grace period are removed too.

Runs in the daemon's housekeeping loop every ``BLOB_SWEEP_SECS``; several daemons
sweeping at once only repeat each other's work.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice

from sqlalchemy import Connection

from specivo_speech.blob import keys
from specivo_speech.blob.base import BlobStore
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, jobs, transcripts
from specivo_speech.store.rows import BlobRef

log = logging.getLogger("daemon.blob_sweep")


@dataclass
class SweepReport:
    listed: int = 0
    young: int = 0
    unknown: int = 0
    orphans_deleted: int = 0
    rows_checked: int = 0
    # (kind, id) of rows whose blob is missing.
    missing: list[tuple[str, uuid.UUID]] = field(default_factory=list)
    incomplete_removed: int = 0
    errors: int = 0

    def eventful(self) -> bool:
        return bool(self.orphans_deleted or self.unknown or self.missing or self.incomplete_removed or self.errors)


@dataclass(frozen=True)
class _RowKind:
    name: str
    page: Callable[[Connection, uuid.UUID | None, int], list[BlobRef]]
    is_stored: Callable[[Connection, TenantContext, uuid.UUID, str], bool]


_ROW_KINDS = (
    _RowKind("file", files.stored_after, files.is_stored),
    _RowKind("transcript", transcripts.stored_after, transcripts.is_stored),
)


# A listed key and what it points at.
_Item = tuple[str, keys.ParsedKey]


def _now() -> datetime:
    return datetime.now(UTC)


class BlobSweeper:
    """One sweep per ``run_once``; keeps its listing positions between runs."""

    def __init__(self, store: BlobStore, grace_secs: float, batch: int, clock: Callable[[], datetime] = _now) -> None:
        self.store = store
        self.grace = timedelta(seconds=grace_secs)
        self.batch = batch
        self._clock = clock
        self._blob_cursor: str | None = None
        self._row_cursors: dict[str, uuid.UUID | None] = {kind.name: None for kind in _ROW_KINDS}

    def run_once(self) -> SweepReport:
        report = SweepReport()
        cutoff = self._clock() - self.grace
        try:
            report.incomplete_removed = self.store.sweep_incomplete(cutoff)
        except Exception as exc:
            report.errors += 1
            log.warning("Could not remove incomplete writes: %s", _short(exc))
        self._sweep_orphans(cutoff, report)
        for kind in _ROW_KINDS:
            self._check_rows(kind, report)
        if report.eventful():
            log.info(
                "Blob sweep: %d listed, %d orphans deleted, %d unknown keys, %d of %d rows without a blob, "
                "%d incomplete writes removed, %d errors",
                report.listed,
                report.orphans_deleted,
                report.unknown,
                len(report.missing),
                report.rows_checked,
                report.incomplete_removed,
                report.errors,
            )
        return report

    # -- blobs without a row ---------------------------------------------------

    def _sweep_orphans(self, cutoff: datetime, report: SweepReport) -> None:
        try:
            page = list(islice(self.store.list(keys.ROOT, start_after=self._blob_cursor), self.batch))
        except Exception as exc:
            report.errors += 1
            log.warning("Could not list blobs: %s", _short(exc))
            return
        self._blob_cursor = page[-1].key if len(page) == self.batch else None
        report.listed += len(page)
        by_tenant: dict[uuid.UUID, list[_Item]] = defaultdict(list)
        for info in page:
            if info.modified >= cutoff:
                report.young += 1
                continue
            parsed = keys.parse(info.key)
            if parsed is None:
                report.unknown += 1
                log.warning("Blob sweep: a key outside the layout is left alone (%d bytes)", info.size)
                continue
            by_tenant[parsed.tenant_id].append((info.key, parsed))
        for tenant_id, items in by_tenant.items():
            try:
                self._sweep_tenant(TenantContext(tenant_id), items, report)
            except Exception as exc:
                report.errors += 1
                log.warning("Blob sweep of tenant %s failed: %s", tenant_id, _short(exc))

    def _sweep_tenant(
        self, tenant: TenantContext, items: list[tuple[str, keys.ParsedKey]], report: SweepReport
    ) -> None:
        ids: dict[str, list[uuid.UUID]] = defaultdict(list)
        for _, parsed in items:
            ids[parsed.kind].append(parsed.id)
        with begin(tenant) as conn:
            wanted = files.live_blob_keys(conn, tenant, ids["file"]) | transcripts.blob_keys(
                conn, tenant, ids["transcript"]
            )
            active_jobs = jobs.unfinished_ids(conn, tenant, ids["work"])
        blobs = self.store.for_tenant(tenant)
        for key, parsed in items:
            if key in wanted or (parsed.kind == "work" and parsed.id in active_jobs):
                continue
            try:
                blobs.delete(key)
            except Exception as exc:
                report.errors += 1
                log.warning("Could not delete the orphan blob of %s %s: %s", parsed.kind, parsed.id, _short(exc))
                continue
            report.orphans_deleted += 1
            log.info("Deleted the orphan blob of %s %s (tenant %s)", parsed.kind, parsed.id, tenant.tenant_id)

    # -- rows without a blob ---------------------------------------------------

    def _check_rows(self, kind: _RowKind, report: SweepReport) -> None:
        try:
            with begin() as conn:
                refs = kind.page(conn, self._row_cursors[kind.name], self.batch)
        except Exception as exc:
            report.errors += 1
            log.warning("Could not read %s rows: %s", kind.name, _short(exc))
            return
        self._row_cursors[kind.name] = refs[-1].id if len(refs) == self.batch else None
        for ref in refs:
            report.rows_checked += 1
            try:
                if self._blob_missing(kind, ref):
                    report.missing.append((kind.name, ref.id))
                    log.warning("The blob of %s %s (tenant %s) is missing", kind.name, ref.id, ref.tenant_id)
            except Exception as exc:
                report.errors += 1
                log.warning("Could not check the blob of %s %s: %s", kind.name, ref.id, _short(exc))

    def _blob_missing(self, kind: _RowKind, ref: BlobRef) -> bool:
        tenant = TenantContext(ref.tenant_id)
        if self.store.for_tenant(tenant).exists(ref.blob_key):
            return False
        # Deleted meanwhile (the row goes before its blob)? Then it is not missing.
        with begin(tenant) as conn:
            return kind.is_stored(conn, tenant, ref.id, ref.blob_key)


def _short(exc: BaseException) -> str:
    return (str(exc).strip() or type(exc).__name__)[:200]
