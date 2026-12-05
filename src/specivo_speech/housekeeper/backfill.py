"""The retention backfill: give rows stored before 0.2.0 an expiry. Added in 0.2.0.

Run by an operator (``specivo-speech retention backfill [--dry-run]``), never on its own:
dating old rows makes the housekeeper delete those already past their date at its next
sweep. A row gets the date a row stored now would get, from the same rules
(``core.retention``), anchored where the service anchors it:

- **jobs** (ended): the record expires ``retain_secs`` after the job ended. The job
  stores the periods it goes by in ``request["expiry"]``, as a job submitted now does.
- **open jobs** (queued or running): they store their periods, and their record is dated
  when they end. A job that is running (or is claimed while the command runs) already read
  its request: what it stores in this run gets no expiry, so the command is run again once
  the open jobs have ended.
- **transcripts**: ``transcript_days`` after they were stored, by their job's periods.
- **outputs** (conversions and edits): ``output_days`` after they were made, by the
  periods of the job that wrote them.
- **uploads**: the source period after they were uploaded or after the last job that
  read them ended, whichever is later; counted again after each later job
  (``keep_after_use_secs``), as for an upload without ``ttl_seconds``.
- **receipts** have no date of their own: the sweep deletes those older than
  ``RETENTION_RECEIPT_DAYS``. They are counted only, never changed.

A job that stored its periods (submitted from 0.2.0 on, or dated by an earlier run) goes
by those; any other row by its tenant's periods now (deployment defaults, the tenant's
own values, within the caps). A row whose rule is "keep until deleted" stays without a
date. Tenants being purged are skipped. Each page of rows is one transaction of its
tenant; every write is conditional on the row still having no date, so a second run, or
one beside the running service, changes nothing that has one. A file a queued or running
job reads is never deleted by the sweep while it does (``deletions.delete_files``), so a
job loses no input: such files are counted as ``held``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection

from specivo_speech.core import retention
from specivo_speech.core.ids import time_bound
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import backfill, files, jobs, tenants

# The kinds of the report, in the order they are worked on (jobs first: transcripts and
# outputs go by the periods their jobs store).
KINDS = ("jobs", "open jobs", "transcripts", "outputs", "uploads", "receipts")
OUTPUT_ROLES = ("converted", "edited")
SOURCE_ROLES = ("source",)
# Tenants whose data is still kept (a purge deletes the rest).
LIVE_TENANTS = ("active", "suspended")


@dataclass
class Tally:
    """One kind of one tenant: rows without an expiry, and what they get."""

    rows: int = 0
    past_due: int = 0  # dated in the past: deleted at the housekeeper's next sweep
    held: int = 0  # dated in the past, but a queued or running job reads the file
    kept: int = 0  # kept until deleted by their rule: no date
    next_expiry: datetime | None = None  # the earliest date still ahead

    def count(self, expires_at: datetime | None, now: datetime, in_use: Callable[[], bool] | None = None) -> None:
        self.rows += 1
        if expires_at is None:
            self.kept += 1
        elif expires_at > now:
            self.next_expiry = expires_at if self.next_expiry is None else min(self.next_expiry, expires_at)
        elif in_use is not None and in_use():
            self.held += 1
        else:
            self.past_due += 1


@dataclass
class BackfillReport:
    dry_run: bool
    tallies: dict[tuple[str, str], Tally] = field(default_factory=dict)  # (kind, tenant name)
    complete: bool = True  # False: stopped part way (a database error)

    def tally(self, kind: str, tenant: str) -> Tally:
        return self.tallies.setdefault((kind, tenant), Tally())

    def total(self, name: str, kinds: Sequence[str] = KINDS) -> int:
        return sum(getattr(t, name) for (kind, _), t in self.tallies.items() if kind in kinds)


def _after(start: datetime, secs: int | None) -> datetime | None:
    return None if secs is None else start + timedelta(seconds=secs)


class _TenantRun:
    """The backfill of one tenant."""

    def __init__(
        self, row: Any, limits: retention.Limits, report: BackfillReport, *, batch: int, now: datetime
    ) -> None:
        self.tenant = TenantContext(row.id)
        self.name = row.name
        self.periods = retention.resolve(limits, row.retention)
        self.limits = limits
        self.report = report
        self.apply = not report.dry_run
        self.batch = batch
        self.now = now

    def run(self) -> None:
        # Jobs last: transcripts and outputs read their job's request as it was before
        # this run, so a dry run and a real run count the same.
        self._pages(
            lambda conn, after: backfill.undated_transcripts(conn, self.tenant, after, self.batch), self._transcripts
        )
        self._pages(
            lambda conn, after: backfill.undated_files(conn, self.tenant, OUTPUT_ROLES, after, self.batch),
            self._outputs,
        )
        self._pages(
            lambda conn, after: backfill.undated_files(conn, self.tenant, SOURCE_ROLES, after, self.batch),
            self._uploads,
        )
        self._pages(lambda conn, after: backfill.undated_jobs(conn, self.tenant, after, self.batch), self._jobs)
        self._receipts()

    def _pages(
        self,
        find: Callable[[Connection, uuid.UUID | None], Sequence[Any]],
        handle: Callable[[Connection, Sequence[Any]], None],
    ) -> None:
        """Each page of rows in a transaction of the tenant, in id order."""
        after: uuid.UUID | None = None
        while True:
            with begin(self.tenant) as conn:
                rows = find(conn, after)
                if rows:
                    handle(conn, rows)
            if len(rows) < self.batch:
                return
            after = rows[-1].id

    def _tally(self, kind: str) -> Tally:
        return self.report.tally(kind, self.name)

    def _in_use(self, conn: Connection, file_id: uuid.UUID) -> Callable[[], bool]:
        return lambda: jobs.reads_file(conn, self.tenant, file_id)

    # -- jobs --------------------------------------------------------------------------

    def _jobs(self, conn: Connection, rows: Sequence[backfill.UndatedJob]) -> None:
        dated = [d for d in (self._job(job) for job in rows) if d is not None]
        if self.apply and dated:
            backfill.date_jobs(conn, self.tenant, dated)

    def _job(self, job: backfill.UndatedJob) -> backfill.JobDate | None:
        stored = retention.stored_periods(job.request) is not None
        periods = retention.job_periods(job.request, job.retain_secs, self.periods)
        request = {**job.request, "expiry": periods.request}
        if job.finished_at is None:  # open: its record is dated when it ends
            if stored:
                return None
            self._tally("open jobs").rows += 1  # no date yet: dated when it ends
            return backfill.JobDate(job.id, request, periods.retain_secs)
        expires_at = _after(job.finished_at, periods.retain_secs)
        if stored and expires_at is None:
            return None  # kept by the periods it stored (0.2.0 on): not a row to backfill
        self._tally("jobs").count(expires_at, self.now)
        return backfill.JobDate(job.id, request, periods.retain_secs, job.finished_at, expires_at)

    # -- transcripts -------------------------------------------------------------------

    def _transcripts(self, conn: Connection, rows: Sequence[backfill.UndatedTranscript]) -> None:
        dated: list[tuple[uuid.UUID, datetime]] = []
        for row in rows:
            periods = retention.job_periods(row.request, row.retain_secs, self.periods)
            expires_at = _after(row.created_at, periods.secs("transcript_days"))
            if expires_at is None and retention.stored_periods(row.request) is not None:
                continue  # kept by the periods its job stored (0.2.0 on)
            self._tally("transcripts").count(expires_at, self.now)
            if expires_at is not None:
                dated.append((row.id, expires_at))
        if self.apply and dated:
            backfill.date_transcripts(conn, self.tenant, dated)

    # -- files -------------------------------------------------------------------------

    def _outputs(self, conn: Connection, rows: Sequence[backfill.UndatedFile]) -> None:
        sources = {r.derived_from_id for r in rows if r.derived_from_id is not None}
        makers = backfill.output_makers(conn, self.tenant, sources)
        dated: list[backfill.FileDate] = []
        for row in rows:
            periods = retention.job_periods(makers.get(row.id), None, self.periods)
            expires_at = _after(row.created_at, periods.secs("output_days"))
            self._tally("outputs").count(expires_at, self.now, self._in_use(conn, row.id))
            dated.append(backfill.FileDate(row.id, expires_at, files.KEPT if expires_at is None else None))
        if self.apply and dated:
            backfill.date_files(conn, self.tenant, dated)

    def _uploads(self, conn: Connection, rows: Sequence[backfill.UndatedFile]) -> None:
        keep = retention.source_expiry(self.periods).keep_secs
        dated: list[backfill.FileDate] = []
        for row in rows:
            used = files.last_use(conn, self.tenant, row.id) if keep is not None else None
            expires_at = _after(max(row.created_at, used or row.created_at), keep)
            self._tally("uploads").count(expires_at, self.now, self._in_use(conn, row.id))
            dated.append(backfill.FileDate(row.id, expires_at, files.KEPT if keep is None else keep))
        if self.apply and dated:
            backfill.date_files(conn, self.tenant, dated)

    # -- receipts ----------------------------------------------------------------------

    def _receipts(self) -> None:
        days = self.limits.receipt_days
        if days is None:
            return
        before = time_bound(self.now - timedelta(days=days), after=False)
        with begin(self.tenant) as conn:
            due = backfill.receipts_before(conn, self.tenant, before)
        if due:
            tally = self._tally("receipts")
            tally.rows += due
            tally.past_due += due


def run(
    limits: retention.Limits,
    *,
    dry_run: bool,
    batch: int = 500,
    now: datetime | None = None,
    into: BackfillReport | None = None,
) -> BackfillReport:
    """Backfill every live tenant (``dry_run``: count only, change nothing). ``into``:
    the report to fill, still holding what was done when the run fails part way (the
    pages done by then are committed)."""
    if batch < 1:
        raise ValueError("batch: 1 or more")
    report = into or BackfillReport(dry_run=dry_run)
    # The process's clock: it only sorts rows into the report's tallies (the sweep decides
    # what is due in SQL) and bounds receipts by their UUID v7 ids, which carry it too.
    at = now or datetime.now(UTC)
    with begin() as conn:
        rows = [t for t in tenants.list_all(conn) if t.status in LIVE_TENANTS]
    for row in sorted(rows, key=lambda t: t.name):
        _TenantRun(row, limits, report, batch=batch, now=at).run()
    return report
