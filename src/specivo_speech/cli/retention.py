"""``specivo-speech retention``: retention tasks of the operator. Added in 0.2.0.

    specivo-speech retention backfill --dry-run   # what would get a date, what is past it
    specivo-speech retention backfill             # store the dates

``backfill`` gives rows stored before 0.2.0 (which have no expiry) the date a row
stored now would get (``housekeeper.backfill``). Rows already past it are deleted at
the housekeeper's next sweep, so run ``--dry-run`` first and read it. Exit codes: 0
done, 1 the schema is not current or the database failed (what was done before stays
done; run it again), 2 bad arguments or settings. Arguments are parsed
before anything that needs the server extra is imported, so ``--help`` works on the
base install. Connection settings: DATABASE_*; periods: RETENTION_*.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from specivo_speech.housekeeper.backfill import BackfillReport


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("1 or more")
    return value


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specivo-speech retention", description="Retention tasks of the operator.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser(
        "backfill",
        help="give rows stored before 0.2.0 an expiry, from the current defaults, caps and tenant values",
        description="Give files, transcripts and job records stored before 0.2.0 the expiry a row stored now "
        "would get. Rows already past it are deleted at the housekeeper's next sweep: run --dry-run first.",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="print what would change, per kind and tenant; change nothing"
    )
    p.add_argument("--batch", type=_positive, default=500, help="rows per transaction (default: %(default)s)")
    return ap


def _when(at: datetime | None) -> str:
    return "-" if at is None else f"{at:%Y-%m-%d %H:%M} UTC"


def render(report: BackfillReport) -> list[str]:
    """The report as lines: a table by kind and tenant, then what to look out for."""
    from specivo_speech.housekeeper.backfill import KINDS

    if report.dry_run:
        title = "Retention backfill, dry run: nothing was changed."
    else:
        title = "Retention backfill: done." if report.complete else "Retention backfill: stopped part way."
    lines = [title, ""]
    head = f"{'kind':12} {'tenant':24} {'rows':>8} {'past due':>9} {'held':>6} {'kept':>6}  next expiry"
    rows = sorted(report.tallies.items(), key=lambda item: (KINDS.index(item[0][0]), item[0][1]))
    lines += [head] + [
        f"{kind:12} {tenant:24} {t.rows:8} {t.past_due:9} {t.held:6} {t.kept:6}  {_when(t.next_expiry)}"
        for (kind, tenant), t in rows
    ]
    if not rows:
        lines.append("(no rows without an expiry)")
    return lines + ["", *_notes(report)]


def _notes(report: BackfillReport) -> list[str]:
    dated = ("jobs", "transcripts", "outputs", "uploads")
    past_due, held = report.total("past_due", dated), report.total("held", dated)
    receipts = report.total("past_due", ["receipts"])
    verb = "would be" if report.dry_run else "are"
    notes = [
        "rows: without an expiry; past due: their date has passed; held: past due, but a queued or running "
        "job reads the file; kept: kept until deleted (no date); open jobs: periods stored, dated when they end."
    ]
    if past_due:
        notes.append(
            f"WARNING: {past_due} rows {verb} dated in the past. The housekeeper deletes them at its next "
            "retention sweep (every HOUSEKEEPER_SWEEP_SECS), with their blobs; a job record waits for its "
            "transcript when that is kept longer."
        )
    if held:
        notes.append(f"{held} files past due are read by a queued or running job: they stay until it ends.")
    if receipts:
        notes.append(
            f"{receipts} deletion receipts are older than RETENTION_RECEIPT_DAYS: the next sweep deletes them "
            "with or without this command."
        )
    open_jobs = report.total("rows", ["open jobs"])
    if open_jobs and not report.dry_run:
        notes.append(
            f"{open_jobs} open jobs got their periods. One that was running, or was claimed while this ran, "
            "stores what it makes in this run without an expiry: run this command again once they have ended."
        )
    elif open_jobs:
        notes.append(
            f"{open_jobs} open jobs would get their periods. Run this command again once they have ended: "
            "what a running job stores in this run gets no expiry."
        )
    if report.dry_run:
        notes.append("Run `specivo-speech retention backfill` without --dry-run to store these dates.")
    return notes


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    from specivo_speech.core.settings import RetentionSettings, load_database_settings

    limits = RetentionSettings().retention_limits()  # invalid: ConfigurationError, exit 2
    load_database_settings().require_database_password()
    from sqlalchemy.exc import SQLAlchemyError

    from specivo_speech.housekeeper import backfill
    from specivo_speech.store import migrate
    from specivo_speech.store.errors import missing_privilege

    try:
        migrate.require_current_schema()
    except (migrate.MigrationError, SQLAlchemyError) as exc:
        if missing_privilege(exc):
            raise  # the command says which role it needs
        print(f"error: {str(exc).strip()[:500]}", file=sys.stderr)
        return 1
    report = backfill.BackfillReport(dry_run=args.dry_run)
    try:
        backfill.run(limits, dry_run=args.dry_run, batch=args.batch, into=report)
    except SQLAlchemyError as exc:
        report.complete = False
        print("\n".join(render(report)))
        if missing_privilege(exc):
            raise
        print(
            f"error: the run stopped: {str(exc).strip()[:500]}\n"
            "What is listed above was done (each page is committed); run the command again to finish.",
            file=sys.stderr,
        )
        return 1
    print("\n".join(render(report)))
    return 0
