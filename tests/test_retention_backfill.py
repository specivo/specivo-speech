"""The retention backfill (``specivo-speech retention backfill``): rows stored before
0.2.0 get the expiry a row stored now would get, the dry run tells what would change and
what is past due, a second run changes nothing, and a job keeps its input while it runs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.local import LocalBlobStore
from specivo_speech.cli import main as cli
from specivo_speech.cli import retention as retention_cli
from specivo_speech.core import retention
from specivo_speech.core.settings import RetentionSettings
from specivo_speech.housekeeper import backfill
from specivo_speech.store import migrate
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import backfill as backfill_repo
from specivo_speech.store.repos import deletions, files, tenants
from specivo_speech.store.tables import files as files_table
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import transcripts as transcripts_table
from tests import helpers
from tests.conftest import Tenant
from tests.test_retention import _derived, _job, _must, _set, _sweeper, _upload

DAY = timedelta(days=1)
LIMITS = RetentionSettings().retention_limits()  # 24 h, 7 d, 30 d, 90 d


@pytest.fixture
def store(tmp_path: Path) -> BlobStore:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return LocalBlobStore(tmp_path / "blobs", scratch_dir=scratch)


def _legacy_job(job_id: uuid.UUID, ended: datetime | None = None) -> None:
    """Make a job look submitted before 0.2.0: no periods, no record retention."""
    request = dict(_must(jobs_table, job_id)["request"])
    request.pop("expiry", None)
    values: dict[str, Any] = {"request": request, "retain_secs": None, "expires_at": None}
    if ended is not None:
        values["finished_at"] = ended
    _set(jobs_table, job_id, **values)


def _legacy_file(file_id: uuid.UUID, created: datetime) -> None:
    _set(files_table, file_id, expires_at=None, keep_after_use_secs=None, created_at=created)


def _legacy_transcribed(store: BlobStore, tenant: Tenant, age: timedelta) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An upload, a succeeded job of it and its transcript, all ``age`` old, as 0.1.0
    stored them (no expiry anywhere)."""
    file_id = _upload(store, tenant)
    helpers.add_recognition_copy(store, tenant.context, file_id)
    job_id = _job(tenant, file_id)
    transcript_id = helpers.succeed(helpers.claim(), store)
    then = datetime.now(UTC) - age
    _legacy_file(file_id, then)
    _legacy_job(job_id, ended=then)
    _set(transcripts_table, transcript_id, expires_at=None, created_at=then)
    return file_id, job_id, transcript_id


def _run(dry_run: bool = False, limits: retention.Limits = LIMITS, batch: int = 2) -> backfill.BackfillReport:
    return backfill.run(limits, dry_run=dry_run, batch=batch)


def _close(a: datetime | None, b: datetime) -> bool:
    return a is not None and abs(a - b) < timedelta(seconds=2)


class TestDryRun:
    def test_counts_by_kind_and_tenant_and_changes_nothing(self, north: Tenant, south: Tenant, store) -> None:
        old = _legacy_transcribed(store, north, age=100 * DAY)  # past every default
        new = _legacy_transcribed(store, south, age=2 * DAY)  # the upload is past due only
        before = [_must(files_table, old[0]), _must(files_table, new[0])]
        report = _run(dry_run=True)
        t = report.tallies
        assert (t["jobs", "north"].rows, t["jobs", "north"].past_due) == (1, 1)
        assert (t["transcripts", "north"].past_due, t["uploads", "north"].past_due) == (1, 1)
        assert t["jobs", "south"].past_due == 0 and t["jobs", "south"].next_expiry is not None
        assert (t["transcripts", "south"].past_due, t["uploads", "south"].past_due) == (0, 1)
        assert report.total("past_due") == 4
        assert [_must(files_table, old[0]), _must(files_table, new[0])] == before
        assert _must(jobs_table, old[1])["expires_at"] is None
        assert "expiry" not in _must(jobs_table, old[1])["request"]
        assert _must(transcripts_table, old[2])["expires_at"] is None

    def test_the_output_names_what_is_past_due(self, north: Tenant, store) -> None:
        _legacy_transcribed(store, north, age=100 * DAY)
        text = "\n".join(retention_cli.render(_run(dry_run=True)))
        assert text.startswith("Retention backfill, dry run: nothing was changed.")
        assert "WARNING: 3 rows would be dated in the past" in text
        assert "transcripts  north" in text and "without --dry-run" in text

    def test_nothing_to_do(self, north: Tenant) -> None:
        text = "\n".join(retention_cli.render(_run(dry_run=True)))
        assert "(no rows without an expiry)" in text and "WARNING" not in text


class TestBackfill:
    def test_dates_follow_the_new_row_rules_and_a_second_run_changes_nothing(self, north: Tenant, store) -> None:
        file_id, job_id, transcript_id = _legacy_transcribed(store, north, age=10 * DAY)
        then = _must(jobs_table, job_id)["finished_at"]
        created = _must(transcripts_table, transcript_id)["created_at"]
        report = _run()
        assert report.total("rows", ["jobs", "transcripts", "uploads"]) == 3
        job = _must(jobs_table, job_id)
        assert job["request"]["expiry"] == {"output_days": 7, "transcript_days": 30, "job_days": 90}
        assert job["retain_secs"] == 90 * 86400 and _close(job["expires_at"], then + 90 * DAY)
        assert _close(_must(transcripts_table, transcript_id)["expires_at"], created + 30 * DAY)
        upload = _must(files_table, file_id)
        # 24 hours after its last use (the job ended when it was uploaded): past due.
        assert upload["keep_after_use_secs"] == 24 * 3600 and _close(upload["expires_at"], then + DAY)
        snapshot = [_must(jobs_table, job_id), _must(transcripts_table, transcript_id), _must(files_table, file_id)]
        again = _run()
        assert again.tallies == {}
        assert [_must(jobs_table, job_id), _must(transcripts_table, transcript_id), _must(files_table, file_id)] == (
            snapshot
        )

    def test_a_row_past_due_goes_at_the_next_sweep(self, north: Tenant, store) -> None:
        file_id, job_id, transcript_id = _legacy_transcribed(store, north, age=100 * DAY)
        sweep = _sweeper(store)
        assert sweep.run_once().files == 0  # undated: kept
        _run()
        report = sweep.run_once()
        assert (report.files, report.transcripts, report.jobs) == (2, 1, 1)
        assert _must(files_table, file_id)["status"] == "deleted"
        assert _must(files_table, file_id)["deleted_at"] is not None
        causes = {r["cause"] for r in _receipts_of(north)}
        assert causes == {"expiry"}

    def test_a_lowered_cap_wins_over_the_tenant_value(self, north: Tenant, store) -> None:
        with begin() as conn:
            tenants.set_retention(conn, north.id, "transcript_days", 100)
        _, _, transcript_id = _legacy_transcribed(store, north, age=DAY)
        created = _must(transcripts_table, transcript_id)["created_at"]
        limits = RetentionSettings(RETENTION_TRANSCRIPT_MAX_DAYS=50).retention_limits()
        _run(limits=limits)
        assert _close(_must(transcripts_table, transcript_id)["expires_at"], created + 50 * DAY)

    def test_each_tenant_by_its_own_periods(self, north: Tenant, south: Tenant, store) -> None:
        with begin() as conn:
            tenants.set_retention(conn, south.id, "source_hours", 72)
            tenants.set_retention(conn, south.id, "transcript_days", 0)
        limits = RetentionSettings(RETENTION_TRANSCRIPT_MAX_DAYS=0).retention_limits()  # no cap: keep allowed
        north_file = _upload(store, north)
        south_file = _upload(store, south)
        _, _, south_transcript = _legacy_transcribed(store, south, age=DAY)
        then = datetime.now(UTC) - 2 * DAY
        _legacy_file(north_file, then)
        _legacy_file(south_file, then)
        report = _run(limits=limits)
        assert _close(_must(files_table, north_file)["expires_at"], then + DAY)
        assert _close(_must(files_table, south_file)["expires_at"], then + 3 * DAY)
        assert _must(transcripts_table, south_transcript)["expires_at"] is None  # kept until deleted
        assert report.tallies["transcripts", "south"].kept == 1

    def test_a_job_that_stored_its_periods_goes_by_them(self, north: Tenant, store) -> None:
        """A transcript of a 0.2.0 job kept until deleted stays so, whatever the tenant's
        periods now."""
        file_id = _upload(store, north)
        helpers.add_recognition_copy(store, north.context, file_id)
        _job(north, file_id, transcript_days=None)
        transcript_id = helpers.succeed(helpers.claim(), store)
        assert _must(transcripts_table, transcript_id)["expires_at"] is None
        report = _run()
        assert _must(transcripts_table, transcript_id)["expires_at"] is None
        assert ("transcripts", "north") not in report.tallies  # not a row to backfill

    def test_an_output_by_the_job_that_wrote_it(self, north: Tenant, store) -> None:
        source = _upload(store, north)
        output = _derived(store, north, source, "converted", keep_secs=None)
        job_id = _job(north, source)
        _set(jobs_table, job_id, type="conversion", result={"output_file_ids": [str(output)]})
        made = datetime.now(UTC) - 3 * DAY
        _legacy_file(output, made)
        request = dict(_must(jobs_table, job_id)["request"])
        request["expiry"] = {**request["expiry"], "output_days": 2}
        _set(jobs_table, job_id, request=request)
        _run()
        # Its job stored 2 days, not the tenant's 7.
        assert _close(_must(files_table, output)["expires_at"], made + 2 * DAY)

    def test_receipts_past_due_are_counted_never_changed(self, north: Tenant, store) -> None:
        old = _legacy_transcribed(store, north, age=DAY)
        with begin(north.context) as conn:
            deletion = deletions.delete_transcripts(conn, north.context, [old[2]], deletions.Asked("api"))
        assert deletion.receipt_id is not None
        report = backfill.run(LIMITS, dry_run=True, now=datetime.now(UTC) + 400 * DAY)
        assert report.tallies["receipts", "north"].past_due == 1
        assert len(_receipts_of(north)) == 1


class TestKeptSince020:
    """Rows stored from 0.2.0 on without a period are marked kept and never dated."""

    KEEP = RetentionSettings(
        RETENTION_SOURCE_HOURS=0, RETENTION_SOURCE_MAX_HOURS=0, RETENTION_OUTPUT_DAYS=0, RETENTION_OUTPUT_MAX_DAYS=0
    ).retention_limits()

    def test_an_upload_and_an_output_kept_by_their_period_stay_kept(self, north: Tenant, store) -> None:
        kept = retention.source_expiry(retention.resolve(self.KEEP, {}))
        upload = _upload(store, north, keep_secs=kept.keep_secs, after_use=kept.after_use)
        output = _derived(store, north, upload, "converted", keep_secs=None)  # its job record is gone
        copy = helpers.add_recognition_copy(store, north.context, upload)
        assert [_must(files_table, f)["keep_after_use_secs"] for f in (upload, output, copy)] == [
            files.KEPT,
            files.KEPT,
            None,
        ]
        before = [_must(files_table, f) for f in (upload, output)]
        assert _run().tallies == {}  # the default periods now: still not dated
        assert [_must(files_table, f) for f in (upload, output)] == before

    def test_an_old_upload_kept_by_the_periods_now_is_marked_once(self, north: Tenant, store) -> None:
        upload = _upload(store, north)
        _legacy_file(upload, datetime.now(UTC) - 10 * DAY)
        assert _run(limits=self.KEEP).tallies["uploads", "north"].kept == 1
        row = _must(files_table, upload)
        assert row["expires_at"] is None and row["keep_after_use_secs"] == files.KEPT
        assert _run().tallies == {}  # decided: a later run with other periods leaves it

    def test_a_tenant_being_purged_is_skipped(self, north: Tenant, store) -> None:
        _, job_id, _ = _legacy_transcribed(store, north, age=100 * DAY)
        with begin() as conn:
            tenants.mark_deleting(conn, north.id)
        assert _run().tallies == {}
        assert _must(jobs_table, job_id)["expires_at"] is None

    def test_a_job_retried_between_the_read_and_the_write_is_left(self, north: Tenant, store) -> None:
        _, job_id, _ = _legacy_transcribed(store, north, age=100 * DAY)
        with begin(north.context) as conn:
            (row,) = backfill_repo.undated_jobs(conn, north.context, None, 10)
        _set(jobs_table, job_id, finished_at=datetime.now(UTC))  # it ended again meanwhile
        date = backfill_repo.JobDate(row.id, {"expiry": {}}, 60, row.finished_at, datetime.now(UTC))
        with begin(north.context) as conn:
            assert backfill_repo.date_jobs(conn, north.context, [date]) == 0
        assert _must(jobs_table, job_id)["expires_at"] is None


class TestOpenJobs:
    def test_a_queued_job_stores_its_periods_and_its_transcript_is_dated(self, north: Tenant, store) -> None:
        file_id = _upload(store, north)
        helpers.add_recognition_copy(store, north.context, file_id)
        job_id = _job(north, file_id)
        _legacy_job(job_id)
        _legacy_file(file_id, datetime.now(UTC) - 3 * DAY)  # past due, but the job reads it
        report = _run()
        assert report.tallies["open jobs", "north"].rows == 1
        assert report.tallies["uploads", "north"].held == 1
        job = _must(jobs_table, job_id)
        assert job["request"]["expiry"]["transcript_days"] == 30 and job["retain_secs"] == 90 * 86400
        assert job["expires_at"] is None and job["status"] == "queued"
        assert _sweeper(store).run_once().files == 0  # read by the queued job: kept
        assert _must(files_table, file_id)["status"] == "ready"
        transcript_id = helpers.succeed(helpers.claim(), store)
        assert _must(transcripts_table, transcript_id)["expires_at"] is not None
        assert _must(jobs_table, job_id)["expires_at"] is not None

    def test_a_running_job_keeps_its_input_and_a_second_run_dates_what_it_stored(self, north: Tenant, store) -> None:
        file_id = _upload(store, north)
        helpers.add_recognition_copy(store, north.context, file_id)
        job_id = _job(north, file_id)
        _legacy_job(job_id)
        claimed = helpers.claim()  # read its request before the backfill
        _legacy_file(file_id, datetime.now(UTC) - 3 * DAY)
        report = _run()
        assert report.tallies["open jobs", "north"].rows == 1 and report.tallies["uploads", "north"].held == 1
        assert "run this command again once they have ended" in "\n".join(retention_cli.render(report))
        assert _sweeper(store).run_once().files == 0
        assert _must(files_table, file_id)["status"] == "ready"  # nothing lost mid-run
        transcript_id = helpers.succeed(claimed, store)
        assert _must(transcripts_table, transcript_id)["expires_at"] is None  # the request it read had none
        assert _must(jobs_table, job_id)["expires_at"] is not None  # retain_secs was stored
        again = _run()
        assert again.tallies["transcripts", "north"].rows == 1
        assert _must(transcripts_table, transcript_id)["expires_at"] is not None


def _receipts_of(tenant: Tenant) -> list[dict[str, Any]]:
    from tests.test_retention import _receipts

    return _receipts(tenant)


class TestCommand:
    @pytest.fixture
    def connected(self, environ: pytest.MonkeyPatch, north: Tenant) -> pytest.MonkeyPatch:
        environ.setenv("ENVIRONMENT", "development")
        environ.setattr(migrate, "require_current_schema", lambda: None)
        return environ

    def test_dry_run_prints_the_report(self, connected, north: Tenant, store, capsys) -> None:
        _legacy_transcribed(store, north, age=100 * DAY)
        assert cli.main(["retention", "backfill", "--dry-run"]) == 0
        out = capsys.readouterr().out
        assert "dry run" in out and "WARNING: 3 rows" in out
        assert _run(dry_run=True).total("rows") == 3  # still undated

    def test_invalid_settings_exit_2(self, connected, capsys) -> None:
        connected.setenv("RETENTION_TRANSCRIPT_DAYS", "400")  # above its cap
        assert cli.main(["retention", "backfill", "--dry-run"]) == 2
        assert "RETENTION_" in capsys.readouterr().err

    def test_an_old_schema_exits_1(self, connected, capsys) -> None:
        def refuse() -> None:
            raise migrate.MigrationError("the database schema is at 0003_deletion_receipts")

        connected.setattr(migrate, "require_current_schema", refuse)
        assert cli.main(["retention", "backfill"]) == 1
        assert "0003_deletion_receipts" in capsys.readouterr().err

    def test_a_database_failure_part_way_exits_1_with_what_was_done(self, connected, north, store, capsys) -> None:
        from sqlalchemy.exc import OperationalError

        def fail(self: Any) -> None:
            raise OperationalError("UPDATE jobs", {}, Exception("connection lost"))

        _legacy_transcribed(store, north, age=DAY)
        connected.setattr(backfill._TenantRun, "run", fail)
        assert cli.main(["retention", "backfill"]) == 1
        captured = capsys.readouterr()
        assert "stopped part way" in captured.out and "run the command again" in captured.err

    def test_bad_arguments_exit_2(self, connected) -> None:
        for argv in (["retention"], ["retention", "backfill", "--batch", "0"]):
            with pytest.raises(SystemExit) as exited:
                cli.main(argv)
            assert exited.value.code == 2
