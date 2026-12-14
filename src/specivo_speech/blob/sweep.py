"""The blob sweep: blobs without a row are deleted, rows without a blob are reported.

The database row is the truth. A blob is stored before its row is committed, so a
young blob without a row may be an upload in flight: only blobs older than the grace
period (``BLOB_ORPHAN_GRACE_SECS``, 24 h; at least 1 h, and above the longest upload
plus the clock skew between hosts and store) are orphans. They come from:

- rows deleted by a cascade (a job's ``transcripts`` rows go with the job), a tenant
  purge, a retention sweep whose blob removal failed;
- a delete whose blob removal failed after the row was gone (the API and the worker
  only log that);
- an upload whose row was never written (a crash between blob and row);
- an attempt of a fetch by URL that died after storing its content.

What counts as wanted, per key kind (``blob.keys.parse``):

- ``files/<id>/content`` and ``files/<id>/content-<attempt>``: the file row exists, names
  this key, and is not ``deleted``;
- ``transcripts/<id>.json.zst``: the transcript row exists, names this key and is not a
  tombstone (deleted);
- ``work/<job_id>/...`` (stage checkpoints): the job is still queued or running. The
  worker removes them itself when the job ends; a job that failed for good starts from
  its first stage when retried, so its checkpoints are not kept.

A key the layout does not make is counted and logged (a warning the first time in a
process, then at debug level), never deleted. Rows whose blob is
missing (a ``ready`` file, a transcript) are logged with their ids and counted; no row
is changed: the worker already fails a job whose source is missing with
``source_missing``, and the transcript row has no state that could say it.

Each run is bounded: at most ``batch`` blobs are listed (continuing after the last key
of the previous run, from the start once the listing is through), at most ``batch``
file rows and ``batch`` transcript rows are checked (continuing by id the same way), at
most ``batch`` incomplete writes (``.tmp`` files, open multipart uploads older than the
grace period) are removed, and the run stops after ``BLOB_SWEEP_MAX_SECS``. Listing is
across tenants; every read and delete after it is per tenant (its own transaction, the
store bound to the tenant). A database error skips one tenant's batch or one row page;
the first store error (anything but "not found") ends the run, since the store is
then likely down for every item. The stop event is checked between items.

``SweepLoop`` runs it in the housekeeper, in a thread of its own, every
``BLOB_SWEEP_SECS``. Only one housekeeper of a deployment sweeps per interval: the run
holds a lease (``store.leases``, the row ``blob_sweep`` of ``service_leases``), and a
housekeeper that does not get it skips that interval. Two runs at once (a store call that
hung past the lease's TTL) only repeat each other's work.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import Any, Protocol

from sqlalchemy import Connection

from specivo_speech.blob import keys
from specivo_speech.blob.base import BlobNotFound, BlobStore
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.leases import BLOB_SWEEP, RunLease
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
    # Why the run ended early: "stopped", "budget" or "store error".
    ended: str | None = None

    def eventful(self) -> bool:
        return bool(
            self.orphans_deleted or self.unknown or self.missing or self.incomplete_removed or self.errors or self.ended
        )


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


class _EndRun(Exception):
    """Ends a run early; ``reason`` goes to ``SweepReport.ended``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Limits:
    """The run's stop event and time budget, checked between items."""

    def __init__(self, stop: threading.Event | None, max_secs: float, clock: Callable[[], datetime]) -> None:
        self._stop = stop
        self._clock = clock
        self._deadline = clock() + timedelta(seconds=max_secs)

    def check(self) -> None:
        if self._stop is not None and self._stop.is_set():
            raise _EndRun("stopped")
        if self._clock() >= self._deadline:
            raise _EndRun("budget")


_warned_unknown = False


def _log_unknown_key(size: int) -> None:
    global _warned_unknown
    level = logging.DEBUG if _warned_unknown else logging.WARNING
    _warned_unknown = True
    log.log(level, "Blob sweep: a key outside the layout is left alone (%d bytes; later ones log at debug)", size)


def _store_error(report: SweepReport, what: str, exc: Exception) -> _EndRun:
    report.errors += 1
    log.warning("Blob sweep: %s failed, ending the run: %s", what, safe_error(exc))
    return _EndRun("store error")


class BlobSweeper:
    """One sweep per ``run_once``; keeps its listing positions between runs."""

    def __init__(
        self,
        store: BlobStore,
        grace_secs: float,
        batch: int,
        max_secs: float = 300.0,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.store = store
        self.grace = timedelta(seconds=grace_secs)
        self.batch = batch
        self.max_secs = max_secs
        self._clock = clock
        self._blob_cursor: str | None = None
        self._row_cursors: dict[str, uuid.UUID | None] = {kind.name: None for kind in _ROW_KINDS}

    def run_once(self, stop: threading.Event | None = None) -> SweepReport:
        report = SweepReport()
        limits = _Limits(stop, self.max_secs, self._clock)
        cutoff = self._clock() - self.grace
        try:
            self._remove_incomplete(cutoff, report)
            self._sweep_orphans(cutoff, report, limits)
            for kind in _ROW_KINDS:
                limits.check()
                self._check_rows(kind, report, limits)
        except _EndRun as end:
            report.ended = end.reason
        if report.eventful():
            log.info(
                "Blob sweep: %d listed, %d orphans deleted, %d unknown keys, %d of %d rows without a blob, "
                "%d incomplete writes removed, %d errors%s",
                report.listed,
                report.orphans_deleted,
                report.unknown,
                len(report.missing),
                report.rows_checked,
                report.incomplete_removed,
                report.errors,
                f"; ended early ({report.ended})" if report.ended else "",
            )
        return report

    def _remove_incomplete(self, cutoff: datetime, report: SweepReport) -> None:
        try:
            report.incomplete_removed = self.store.sweep_incomplete(cutoff, self.batch)
        except Exception as exc:
            raise _store_error(report, "removing incomplete writes", exc) from exc

    # -- blobs without a row ---------------------------------------------------

    def _sweep_orphans(self, cutoff: datetime, report: SweepReport, limits: _Limits) -> None:
        limits.check()
        try:
            page = list(islice(self.store.list(keys.ROOT, start_after=self._blob_cursor), self.batch))
        except Exception as exc:
            raise _store_error(report, "listing blobs", exc) from exc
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
                _log_unknown_key(info.size)
                continue
            by_tenant[parsed.tenant_id].append((info.key, parsed))
        for tenant_id, items in by_tenant.items():
            limits.check()
            tenant = TenantContext(tenant_id)
            try:
                orphans = self._orphans(tenant, items)
            except Exception as exc:
                report.errors += 1
                log.warning("Blob sweep of tenant %s failed: %s", tenant_id, safe_error(exc))
                continue
            self._delete_orphans(tenant, orphans, report, limits)

    def _orphans(self, tenant: TenantContext, items: list[_Item]) -> list[_Item]:
        """The items no row of the tenant wants."""
        ids: dict[str, list[uuid.UUID]] = defaultdict(list)
        for _, parsed in items:
            ids[parsed.kind].append(parsed.id)
        with begin(tenant) as conn:
            wanted = files.live_blob_keys(conn, tenant, ids["file"]) | transcripts.blob_keys(
                conn, tenant, ids["transcript"]
            )
            active_jobs = jobs.unfinished_ids(conn, tenant, ids["work"])
        return [
            (key, parsed)
            for key, parsed in items
            if key not in wanted and not (parsed.kind == "work" and parsed.id in active_jobs)
        ]

    def _delete_orphans(
        self, tenant: TenantContext, orphans: list[_Item], report: SweepReport, limits: _Limits
    ) -> None:
        blobs = self.store.for_tenant(tenant)
        for key, parsed in orphans:
            limits.check()
            try:
                blobs.delete(key)
            except BlobNotFound:
                continue
            except Exception as exc:
                raise _store_error(report, f"deleting the orphan blob of {parsed.kind} {parsed.id}", exc) from exc
            report.orphans_deleted += 1
            log.info("Deleted the orphan blob of %s %s (tenant %s)", parsed.kind, parsed.id, tenant.tenant_id)

    # -- rows without a blob ---------------------------------------------------

    def _check_rows(self, kind: _RowKind, report: SweepReport, limits: _Limits) -> None:
        try:
            with begin() as conn:
                refs = kind.page(conn, self._row_cursors[kind.name], self.batch)
        except Exception as exc:
            report.errors += 1
            log.warning("Could not read %s rows: %s", kind.name, safe_error(exc))
            return
        self._row_cursors[kind.name] = refs[-1].id if len(refs) == self.batch else None
        for ref in refs:
            limits.check()
            report.rows_checked += 1
            if self._blob_missing(kind, ref, report, limits):
                report.missing.append((kind.name, ref.id))
                log.warning("The blob of %s %s (tenant %s) is missing", kind.name, ref.id, ref.tenant_id)

    def _blob_missing(self, kind: _RowKind, ref: BlobRef, report: SweepReport, limits: _Limits) -> bool:
        tenant = TenantContext(ref.tenant_id)
        try:
            if self.store.for_tenant(tenant).exists(ref.blob_key):
                return False
        except Exception as exc:
            raise _store_error(report, f"checking the blob of {kind.name} {ref.id}", exc) from exc
        # Deleted meanwhile (the row goes before its blob)? Then it is not missing.
        limits.check()
        try:
            with begin(tenant) as conn:
                return kind.is_stored(conn, tenant, ref.id, ref.blob_key)
        except Exception as exc:
            report.errors += 1
            log.warning("Could not check the row of %s %s: %s", kind.name, ref.id, safe_error(exc))
            return False


class Sweeper(Protocol):
    def run_once(self, stop: threading.Event | None = None) -> Any: ...


class SweepLoop:
    """Run ``sweeper`` every ``every_secs`` (the first time ``first_after_secs`` after
    the start) in a daemon thread of its own, each run under ``lease`` (default: the blob
    sweep's, for the sweeper's ``max_secs``). ``stop()`` ends the current run between items
    and joins the thread. The housekeeper's retention sweep runs in one too, with a lease of
    its own."""

    def __init__(
        self,
        sweeper: Sweeper,
        every_secs: float,
        first_after_secs: float = 0.0,
        lease: RunLease | None = None,
        name: str = "blob-sweep",
    ) -> None:
        self.sweeper = sweeper
        self.every_secs = every_secs
        self.first_after_secs = first_after_secs
        self.lease = lease or RunLease.for_run(BLOB_SWEEP, float(getattr(sweeper, "max_secs", 300.0)))
        self.name = name
        self.runs = 0
        self.skipped = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> SweepLoop:
        self._thread.start()
        return self

    def stop(self, timeout: float = 30.0) -> bool:
        """Stop and wait up to ``timeout``; False when the thread is still in a store
        call (it touches no database after it, since every step checks the stop)."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        if self._thread.is_alive():
            log.warning("The %s did not stop within %.0fs; leaving it", self.name, timeout)
            return False
        return True

    def run_now(self) -> Any:
        """One run under the lease; None when another process holds it."""
        try:
            if not self.lease.try_take():
                self.skipped += 1
                log.debug("%s: another process holds the lease; skipping this interval", self.name)
                return None
        except Exception as exc:
            log.warning("%s: could not take the lease: %s", self.name, safe_error(exc))
            return None
        try:
            self.runs += 1
            return self.sweeper.run_once(self._stop)
        finally:
            self.lease.release()

    def _run(self) -> None:
        if self._stop.wait(self.first_after_secs):
            return
        while not self._stop.is_set():
            try:
                self.run_now()
            except Exception as exc:
                log.warning("%s failed: %s", self.name, safe_error(exc))
            self._stop.wait(self.every_secs)
