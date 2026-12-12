"""The retention sweep: delete what has expired, with a receipt for every deletion.

One run, every ``HOUSEKEEPER_SWEEP_SECS``, takes these steps in order. Each step works
through its due rows ``HOUSEKEEPER_SWEEP_BATCH`` at a time until none is left; the run
stops after ``HOUSEKEEPER_SWEEP_MAX_SECS`` or at shutdown, between batches (the rest
waits for the next run). A row that fails is logged and skipped; the others go on.

0. **Tenant purges** (``housekeeper.purge``), first: a tenant being deleted must not
   wait behind a backlog of expiries.
1. **Files** whose ``expires_at`` has passed. An upload kept "after use"
   (``keep_after_use_secs``) whose last job ended less than that long ago gets a later
   expiry instead. A file a queued or running job reads stays (its expiry moves on by
   ``IN_USE_DELAY_SECS``). The others are deleted through ``store.repos.deletions``
   (cause ``expiry``), with their recognition audio; then their blobs go.
   Then **fetches by URL** (added in 0.4.0) still pending ``URL_FETCH_MAX_AGE_SECS`` after
   their file was created (at least the longest the configured attempts can take; also
   when the fetch loop is off) end ``failed`` with ``expired``, their URL cleared and their
   file ``failed``.
2. **Transcripts** whose ``expires_at`` has passed become tombstones (cause ``expiry``:
   410 ``transcript_expired``); their blobs go.
3. **Job records** whose ``expires_at`` has passed and whose transcript is gone (a job
   with a live transcript is not a candidate, so it cannot block the step); their
   events and transcript tombstones go with them; one receipt per tenant and batch lists
   the job ids.
4. **File tombstones** older than the deployment's longest job retention that no job
   reads and no file was made from (the others are not candidates). No content and no
   receipt: the receipt of the deletion stays.
5. **Receipts** older than ``RETENTION_RECEIPT_DAYS``.
6. Expired ``Idempotency-Key`` records, and the rows of recognize calls whose process was
   killed (``recognize_calls``, added in 0.4.0).
7. **Webhook deliveries** and outbox events older than ``WEBHOOK_DELIVERIES_KEEP_DAYS``.
8. **Expiry notices** (added in 0.3.0, ``housekeeper.notices``): ``file.expiring`` events
   for files that expire within ``WEBHOOK_FILE_EXPIRING_HOURS``.
9. **Audit rows** past the audit log's own retention.
10. **Usage records** (added in 0.4.0) from before the window of ``RETENTION_USAGE_MONTHS``
   (``core.retention.usage_kept_from``), of every tenant, suspended and purged ones too. Last:
   a long first run must not use up the time of the other steps.

Every step finds its rows across tenants (``@cross_tenant``, through a partial index on
the expiry) and deletes each tenant's rows in a transaction of that tenant, checking the
expiry again under the row lock: two housekeepers running at once delete each row once.
Each run also holds a lease (``store.leases``, the row ``retention_sweep`` of
``service_leases``), so normally only one housekeeper runs it per interval.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Any

from specivo_speech.blob.base import BlobStore
from specivo_speech.core import metrics
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.ids import time_bound
from specivo_speech.core.retention import DAY, Limits, usage_kept_from
from specivo_speech.core.tenant import TenantContext
from specivo_speech.housekeeper import notices, purge
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import (
    audit,
    clock,
    deletions,
    expiry,
    files,
    idempotency,
    recognize_calls,
    transcripts,
    url_fetches,
    usage,
)
from specivo_speech.webhooks import dispatch

log = logging.getLogger("housekeeper.retention")

# A file a job reads when it expires is looked at again this much later.
IN_USE_DELAY_SECS = 3600
# File tombstones are kept at least this long (a receipt names them, a job may still).
MIN_TOMBSTONE_SECS = 7 * DAY
# The smallest page of the usage records step, whatever the batch: it stops at a page without an
# old record, so a tiny page could stop it at a few records out of order.
MIN_USAGE_PAGE = 500


@dataclass
class RetentionReport:
    """What one run deleted, by step."""

    files: int = 0
    files_kept: int = 0  # expiry moved on: used recently, or in use
    transcripts: int = 0
    jobs: int = 0
    tombstones: int = 0
    receipts: int = 0
    idempotency_keys: int = 0
    recognize_calls: int = 0  # calls in flight of a killed process, past their expiry
    webhook_deliveries: int = 0
    url_fetches_expired: int = 0  # fetches by URL pending too long: failed, URL cleared
    expiry_notices: int = 0  # file.expiring events written
    usage_records: int = 0
    tenants_purged: int = 0
    leftovers: int = 0  # purged tenants with rows or blobs of requests that were in flight
    blobs_removed: int = 0
    audit_rows: int = 0  # audit rows past their retention
    errors: int = 0  # rows, tenants or blobs that failed (logged and skipped)
    failed_steps: list[str] = field(default_factory=list)
    complete: bool = True  # False: stopped (deadline or shutdown) before the last step


_AUDITED = (
    "files",
    "transcripts",
    "jobs",
    "tombstones",
    "receipts",
    "idempotency_keys",
    "webhook_deliveries",
    "url_fetches_expired",
    "usage_records",
    "tenants_purged",
    "blobs_removed",
    "errors",
)


def _audit(report: RetentionReport) -> None:
    """One ``retention.run`` row for a run that deleted something or failed somewhere
    (a run with nothing to do writes none)."""
    counts = {name: getattr(report, name) for name in _AUDITED}
    if not any(counts.values()) and not report.failed_steps:
        return
    try:
        with begin() as conn:
            audit.record(conn, audit.AuditEntry(audit.Action.RETENTION_RUN, "system", details=counts))
    except Exception as exc:
        log.warning("Retention sweep: could not write its audit row: %s", type(exc).__name__)


def _by_tenant(rows: Iterable[Any]) -> list[tuple[uuid.UUID, list[uuid.UUID]]]:
    ordered = sorted(rows, key=lambda r: str(r.tenant_id))
    return [(tenant_id, [r.id for r in group]) for tenant_id, group in groupby(ordered, key=lambda r: r.tenant_id)]


def _finish(store: BlobStore, tenant: TenantContext, deletion: deletions.Deletion, report: RetentionReport) -> None:
    removed = store.for_tenant(tenant).remove(deletion.keys)
    report.blobs_removed += removed
    report.errors += len(deletion.keys) - removed
    if deletion.receipt_id is not None:
        with begin(tenant) as conn:
            deletions.complete(conn, tenant, deletion.receipt_id, removed)


# The rows of a run counted in ``speech_retention_deleted_total``, by kind.
_DELETED_KINDS = (
    "files",
    "transcripts",
    "jobs",
    "tombstones",
    "receipts",
    "idempotency_keys",
    "webhook_deliveries",
    "usage_records",
    "tenants_purged",
    "blobs_removed",
)


def prime_metrics() -> None:
    """``speech_retention_deleted_total`` of every kind at 0."""
    metrics.prime(metrics.RETENTION_DELETED, [(kind,) for kind in _DELETED_KINDS])


def _count(report: RetentionReport) -> None:
    for kind in _DELETED_KINDS:
        if amount := getattr(report, kind):
            metrics.RETENTION_DELETED.labels(kind).inc(amount)


class _Budget:
    """When a run must stop: its deadline, or shutdown."""

    def __init__(self, max_secs: float, stop: threading.Event | None) -> None:
        self.deadline = time.monotonic() + max_secs
        self.stop = stop

    def spent(self) -> bool:
        return (self.stop is not None and self.stop.is_set()) or time.monotonic() > self.deadline


@dataclass(frozen=True)
class WebhookRetention:
    """The sweep's webhook steps: deliveries kept ``keep_secs`` (None: not pruned), and
    ``file.expiring`` notices ``expiring_notice_secs`` before an expiry (0: none)."""

    keep_secs: float | None = None
    expiring_notice_secs: float = 0.0


class RetentionSweeper:
    """One retention run (``run_once``); ``blob.sweep.SweepLoop`` runs it periodically."""

    def __init__(
        self,
        store: BlobStore,
        limits: Limits,
        *,
        batch: int = 500,
        max_secs: float = 120.0,
        webhooks: WebhookRetention | None = None,
    ) -> None:
        self.store = store
        # Fetches by URL pending longer than this are failed (None: not swept).
        self.fetch_max_age_secs: float | None = None
        self.limits = limits
        self.batch = batch
        self.max_secs = max_secs
        self.webhooks = webhooks or WebhookRetention()
        # Told after each run whether every step succeeded (the worker row's health).
        self.on_result: Callable[[bool], None] | None = None

    @property
    def tombstone_secs(self) -> int:
        """How long a file tombstone stays: the longest a job record may be kept (a job
        names its input), at least ``MIN_TOMBSTONE_SECS``; without a cap, never removed."""
        cap = self.limits.cap_secs("job_days")
        return 0 if cap is None else max(cap, MIN_TOMBSTONE_SECS)

    def steps(self) -> list[tuple[str, Callable[[RetentionReport, _Budget], None]]]:
        return [
            ("purges", self._purges),
            ("files", self._files),
            ("url_fetches", self._url_fetches),
            ("transcripts", self._transcripts),
            ("jobs", self._jobs),
            ("tombstones", self._tombstones),
            ("receipts", self._receipts),
            ("idempotency_keys", self._idempotency_keys),
            ("recognize_calls", self._recognize_calls),
            ("webhook_deliveries", self._webhook_deliveries),
            ("expiry_notices", self._expiry_notices),
            ("audit_log", self._audit_log),
            ("usage_records", self._usage_records),
        ]

    def run_once(self, stop: threading.Event | None = None) -> RetentionReport:
        report = RetentionReport()
        budget = _Budget(self.max_secs, stop)
        for name, step in self.steps():
            if budget.spent():
                report.complete = False
                break
            try:
                step(report, budget)
            except Exception as exc:
                report.failed_steps.append(name)
                log.warning("Retention sweep, %s: %s", name, safe_error(exc))
        if budget.spent():
            report.complete = False
        log.info("Retention sweep: %s", report)
        _count(report)
        _audit(report)
        if self.on_result is not None:
            self.on_result(not report.failed_steps and not report.errors)
        return report

    def _audit_log(self, report: RetentionReport, budget: _Budget) -> None:
        """Audit rows past ``audit_settings.retention_days``, through the owner's
        ``audit_log_expire`` (which writes its own ``audit_log.expired`` row)."""
        while not budget.spent():
            with begin() as conn:
                removed = audit.expire(conn, self.batch)
            report.audit_rows += removed
            if removed < self.batch:
                return

    def _batches(
        self,
        budget: _Budget,
        find: Callable[[Any, set[uuid.UUID]], Sequence[Any]],
        handle: Callable[[Sequence[Any]], int],
    ) -> None:
        """Find due rows and handle them, batch after batch, until a batch comes back
        short or the budget is spent. Rows looked at once in this run are left out of the
        next queries, so rows that fail (or stay) never hold the head of the queue."""
        seen: set[uuid.UUID] = set()
        while not budget.spent():
            with begin() as conn:
                due = find(conn, seen)
            if not due:
                return
            seen.update(r.id for r in due)
            handle(due)
            if len(due) < self.batch:
                return

    def _each_tenant(
        self,
        report: RetentionReport,
        name: str,
        due: Sequence[Any],
        work: Callable[[TenantContext, list[uuid.UUID]], int],
    ) -> int:
        """Run ``work`` per tenant; one tenant failing is logged and counted, and the
        others go on."""
        moved = 0
        for tenant_id, ids in _by_tenant(due):
            try:
                moved += work(TenantContext(tenant_id), ids)
            except Exception as exc:
                report.errors += 1
                log.warning("Retention sweep, %s of tenant %s: %s", name, tenant_id, safe_error(exc))
        return moved

    # -- 0. tenant purges ------------------------------------------------------------

    def _purges(self, report: RetentionReport, budget: _Budget) -> None:
        for result in purge.purge_pending(self.store, budget.spent):
            report.errors += result.failed
            if result.done and result.leftover:
                report.leftovers += 1
            elif result.done:
                report.tenants_purged += 1
            report.blobs_removed += result.blobs

    # -- 1. files --------------------------------------------------------------------

    def _files(self, report: RetentionReport, budget: _Budget) -> None:
        def handle(due: Sequence[Any]) -> int:
            return self._each_tenant(
                report, "files", due, lambda tenant, ids: self._expire_files(report, tenant, ids, budget)
            )

        self._batches(budget, lambda conn, seen: files.expired(conn, self.batch, seen), handle)

    def _expire_files(
        self, report: RetentionReport, tenant: TenantContext, file_ids: list[uuid.UUID], budget: _Budget
    ) -> int:
        moved = 0
        for file_id in file_ids:
            if budget.spent():
                break
            try:
                deletion = self._expire_file(tenant, file_id)
            except Exception as exc:
                report.errors += 1
                log.warning("Retention sweep, file %s of tenant %s: %s", file_id, tenant.tenant_id, safe_error(exc))
                continue
            moved += 1
            if deletion is None:
                report.files_kept += 1
            elif deletion.receipt_id is not None:
                report.files += len(deletion.file_ids)
                _finish(self.store, tenant, deletion, report)
        return moved

    def _expire_file(self, tenant: TenantContext, file_id: uuid.UUID) -> deletions.Deletion | None:
        """Delete one expired file (and its recognition audio); None when it stays."""
        with begin(tenant) as conn:
            now = clock.now(conn)  # the clock ``expires_at`` and ``finished_at`` were set by
            file = files.get(conn, tenant, file_id, lock="update")
            if file is None or file.status == "deleted" or file.expires_at is None or file.expires_at > now:
                return deletions.Deletion(None, [], [])
            if file.keep_after_use_secs:
                used = files.last_use(conn, tenant, file_id)
                until = used + timedelta(seconds=file.keep_after_use_secs) if used is not None else None
                if until is not None and until > now:
                    files.extend_expiry(conn, tenant, file_id, until)
                    return None
            deletion = deletions.delete_files(conn, tenant, [file_id], deletions.Asked("expiry"), skip_in_use=True)
            if deletion.receipt_id is None:  # a queued or running job reads it
                files.extend_expiry(conn, tenant, file_id, now + timedelta(seconds=IN_USE_DELAY_SECS))
                return None
            return deletion

    # -- 2. transcripts --------------------------------------------------------------

    def _transcripts(self, report: RetentionReport, budget: _Budget) -> None:
        def work(tenant: TenantContext, ids: list[uuid.UUID]) -> int:
            with begin(tenant) as conn:
                deletion = deletions.delete_transcripts(conn, tenant, ids, deletions.Asked("expiry"))
            report.transcripts += len(deletion.transcript_ids)
            _finish(self.store, tenant, deletion, report)
            return len(deletion.transcript_ids)

        self._batches(
            budget,
            lambda conn, seen: transcripts.expired(conn, self.batch, seen),
            lambda due: self._each_tenant(report, "transcripts", due, work),
        )

    # -- 3. job records --------------------------------------------------------------

    def _jobs(self, report: RetentionReport, budget: _Budget) -> None:
        def work(tenant: TenantContext, ids: list[uuid.UUID]) -> int:
            with begin(tenant) as conn:
                gone = expiry.delete_expired_jobs(conn, tenant, ids)
                deletions.record_jobs(conn, tenant, gone, deletions.Asked("expiry"))
            report.jobs += len(gone)
            return len(gone)

        self._batches(
            budget,
            lambda conn, seen: expiry.expired_jobs(conn, self.batch, seen),
            lambda due: self._each_tenant(report, "jobs", due, work),
        )

    # -- 4. file tombstones ----------------------------------------------------------

    def _tombstones(self, report: RetentionReport, budget: _Budget) -> None:
        keep = self.tombstone_secs
        if keep <= 0:
            return

        def work(tenant: TenantContext, ids: list[uuid.UUID]) -> int:
            with begin(tenant) as conn:
                gone = len(files.delete_tombstones(conn, tenant, ids))
            report.tombstones += gone
            return gone

        self._batches(
            budget,
            lambda conn, seen: files.tombstones(conn, keep, self.batch, seen),
            lambda due: self._each_tenant(report, "tombstones", due, work),
        )

    # -- 5 to 7. receipts, idempotency keys, webhook deliveries ----------------------

    def _receipts(self, report: RetentionReport, budget: _Budget) -> None:
        days = self.limits.receipt_days
        if days is None:
            return
        # Receipts are compared by their UUID v7 id, whose time is the writing process's
        # clock, not the database's (``dispatch.prune`` does the same).
        before = time_bound(datetime.now(UTC) - timedelta(days=days), after=False)
        while not budget.spent():
            with begin() as conn:
                gone = deletions.expire(conn, before, self.batch)
            report.receipts += gone
            if gone < self.batch:
                return

    def _url_fetches(self, report: RetentionReport, budget: _Budget) -> None:
        if self.fetch_max_age_secs is None:
            return
        while not budget.spent():
            with begin() as conn:
                closed = url_fetches.close_stale(conn, self.fetch_max_age_secs, self.batch)
            report.url_fetches_expired += closed
            if closed < self.batch:
                return

    def _idempotency_keys(self, report: RetentionReport, budget: _Budget) -> None:
        while not budget.spent():
            with begin() as conn:
                gone = idempotency.delete_expired(conn, self.batch)
            report.idempotency_keys += gone
            if gone < self.batch:
                return

    def _recognize_calls(self, report: RetentionReport, budget: _Budget) -> None:
        with begin() as conn:  # a handful of rows: one statement
            report.recognize_calls += recognize_calls.sweep(conn)

    def _webhook_deliveries(self, report: RetentionReport, budget: _Budget) -> None:
        if self.webhooks.keep_secs is not None:
            report.webhook_deliveries += dispatch.prune(self.webhooks.keep_secs, batch=self.batch)

    # -- 8. expiry notices -----------------------------------------------------------

    def _expiry_notices(self, report: RetentionReport, budget: _Budget) -> None:
        written, failed = notices.notify_expiring(self.webhooks.expiring_notice_secs, self.batch, budget.spent)
        report.expiry_notices += written
        report.errors += failed

    # -- 10. usage records -----------------------------------------------------------

    def _usage_records(self, report: RetentionReport, budget: _Budget) -> None:
        """The window is counted from the earlier of the database's clock and this process's: one
        clock far ahead must not delete records that cannot be brought back."""
        with begin() as conn:
            now = min(clock.now(conn), datetime.now(UTC))
        before = usage_kept_from(now, self.limits.usage_months)
        page_size = max(self.batch, MIN_USAGE_PAGE)
        last_id: int | None = 0
        while before is not None and last_id is not None and not budget.spent():
            with begin() as conn:
                page = usage.expire(conn, before, last_id, page_size)
            report.usage_records += page.deleted
            last_id = page.last_id
