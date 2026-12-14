"""Retention and deletion: expiry, the housekeeper's sweeps, tenant purges, receipts.

The done condition: nothing outlives its ``expires_at`` by more than one sweep, a
deleted file leaves no blob behind (on the local store and on the S3 test server), a
purge leaves no row and no blob of its tenant and touches nothing of another, and every
deletion has its receipt.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobStore
from specivo_speech.core import retention
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import ConfigurationError, RetentionSettings
from specivo_speech.housekeeper.retention import RetentionSweeper
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import deletions, files, jobs, tenants, transcripts
from specivo_speech.store.tables import (
    TENANT_TABLES,
    deletion_receipts,
)
from specivo_speech.store.tables import files as files_table
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import transcripts as transcripts_table
from specivo_speech.store.types import utc_after
from tests import helpers
from tests.conftest import Tenant, auth_headers, other_headers
from tests.v1 import error, field_codes, transcribe, upload

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

PAST = datetime(2000, 1, 1, tzinfo=UTC)
DEFAULT_LIMITS = RetentionSettings().retention_limits()


@pytest.fixture
def test_settings(tmp_path):
    """The API's test settings with a loopback webhook receiver allowed."""
    from tests.webhooks_kit import local_settings

    return local_settings(tmp_path)


def _sweeper(
    store: BlobStore, limits: retention.Limits = DEFAULT_LIMITS, batch: int = 50, **kw: Any
) -> RetentionSweeper:
    return RetentionSweeper(store, limits, batch=batch, **kw)


def _set(table: Any, row_id: uuid.UUID, **values: Any) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(update(table).where(table.c.id == row_id).values(**values))


def _row(table: Any, row_id: uuid.UUID) -> dict[str, Any] | None:
    with guard.unguarded(), begin() as conn:
        found = conn.execute(select(table).where(table.c.id == row_id)).mappings().first()
    return dict(found) if found is not None else None


def _must(table: Any, row_id: uuid.UUID) -> dict[str, Any]:
    found = _row(table, row_id)
    assert found is not None
    return found


def _blobs(store: BlobStore, tenant: Tenant) -> set[str]:
    return {info.key for info in store.list(blob_keys.tenant_prefix(tenant.context))}


def _receipts(tenant: Tenant) -> list[dict[str, Any]]:
    with guard.unguarded(), begin() as conn:
        stmt = select(deletion_receipts).where(deletion_receipts.c.tenant_id == tenant.id).order_by("id")
        return [dict(r) for r in conn.execute(stmt).mappings()]


def _upload(store: BlobStore, tenant: Tenant, keep_secs: int | None = 3600, after_use: bool = True) -> uuid.UUID:
    file_id = new_id()
    key = blob_keys.file_content(tenant.context, file_id)
    stored = store.for_tenant(tenant.context).put_bytes(key, b"spoken words")
    with begin(tenant.context) as conn:
        files.create(
            conn,
            tenant.context,
            files.NewFile(
                id=file_id,
                blob_key=key,
                size=stored.size,
                sha256=stored.sha256,
                filename="lesson.mp3",
                keep_secs=keep_secs,
                after_use=after_use,
            ),
        )
    return file_id


def _derived(store: BlobStore, tenant: Tenant, source: uuid.UUID, role: str, keep_secs: int | None) -> uuid.UUID:
    file_id = new_id()
    key = blob_keys.file_content(tenant.context, file_id)
    stored = store.for_tenant(tenant.context).put_bytes(key, b"derived audio")
    with begin(tenant.context) as conn:
        files.create_derived(
            conn,
            tenant.context,
            files.NewDerivedFile(
                id=file_id,
                derived_from_id=source,
                role=role,
                blob_key=key,
                size=stored.size,
                sha256=stored.sha256,
                keep_secs=keep_secs,
            ),
        )
    return file_id


def _job(
    tenant: Tenant, file_id: uuid.UUID, *, transcript_days: int | None = 30, job_days: int | None = 90
) -> uuid.UUID:
    request = {
        "transcription": {"language": "en"},
        "expiry": {"transcript_days": transcript_days, "output_days": 7, "job_days": job_days},
    }
    with begin(tenant.context) as conn:
        job = jobs.create(
            conn,
            tenant.context,
            jobs.NewJob(
                id=new_id(),
                request=request,
                plan=helpers.plan_of(request),
                input_file_id=file_id,
                pool="inference",
                retain_secs=None if job_days is None else job_days * 86400,
                trace_parent=None,
            ),
        )
    return job.id


def _transcribed(store: BlobStore, tenant: Tenant, **expiry: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A file, a succeeded job of it and its transcript: (file, job, transcript)."""
    file_id = _upload(store, tenant)
    helpers.add_recognition_copy(store, tenant.context, file_id)
    job_id = _job(tenant, file_id, **expiry)
    claimed = helpers.claim()
    assert claimed.id == job_id
    return file_id, job_id, helpers.succeed(claimed, store)


# -- settings and policy -------------------------------------------------------------


class TestPolicy:
    def test_defaults_and_caps(self) -> None:
        limits = RetentionSettings().retention_limits()
        assert limits.by_kind["source_hours"] == retention.Limit(24, 720)
        assert limits.by_kind["transcript_days"] == retention.Limit(30, 365)
        assert limits.receipt_days == 365
        assert retention.resolve(limits, {}) == retention.Periods(24, 7, 30, 90)

    def test_a_tenant_lengthens_within_the_cap_and_a_lowered_cap_wins(self) -> None:
        limits = RetentionSettings(RETENTION_TRANSCRIPT_MAX_DAYS=100).retention_limits()
        assert retention.tenant_setting(limits, "transcript_days", 100) == 100
        assert retention.resolve(limits, {"transcript_days": 100}).transcript_days == 100
        with pytest.raises(retention.RetentionTooLong):
            retention.tenant_setting(limits, "transcript_days", 101)
        with pytest.raises(retention.RetentionTooLong):  # keep for ever: only without a cap
            retention.tenant_setting(limits, "transcript_days", 0)
        lowered = RetentionSettings(RETENTION_TRANSCRIPT_MAX_DAYS=50).retention_limits()
        assert retention.resolve(lowered, {"transcript_days": 100}).transcript_days == 50

    def test_without_a_cap_a_tenant_may_keep_until_deleted(self) -> None:
        limits = RetentionSettings(RETENTION_JOB_DAYS=0, RETENTION_JOB_MAX_DAYS=0).retention_limits()
        assert retention.resolve(limits, {}).job_days is None
        assert retention.tenant_setting(limits, "job_days", 0) == 0

    @pytest.mark.parametrize(
        "values",
        [
            {"RETENTION_TRANSCRIPT_DAYS": 400},  # above its cap
            {"RETENTION_SOURCE_HOURS": 0},  # keep for ever, but capped
        ],
    )
    def test_a_default_beyond_its_cap_is_refused(self, values: dict[str, int]) -> None:
        with pytest.raises(ConfigurationError, match="RETENTION_"):
            RetentionSettings(**values)  # ty: ignore[invalid-argument-type]

    def test_a_job_carries_its_periods(self) -> None:
        own = retention.Periods(24, 7, 30, 90)
        assert retention.job_expiry(own, transcript_days=5) == {"output_days": 7, "transcript_days": 5, "job_days": 90}
        assert retention.stored_secs({"expiry": {"transcript_days": 2}}, "transcript_days") == 2 * 86400
        assert retention.stored_secs({}, "transcript_days") is None  # a job of 0.1.0: kept


# -- files ---------------------------------------------------------------------------


class TestFileExpiry:
    def test_an_expired_upload_goes_with_its_recognition_audio_and_leaves_no_blob(
        self, north: Tenant, blob_store: BlobStore
    ) -> None:
        file_id = _upload(blob_store, north)
        copy_id = helpers.add_recognition_copy(blob_store, north.context, file_id)
        _set(files_table, file_id, expires_at=PAST)
        report = _sweeper(blob_store).run_once()
        assert (report.files, report.blobs_removed, report.failed_steps) == (2, 2, [])
        assert _blobs(blob_store, north) == set()
        for gone in (file_id, copy_id):
            row = _row(files_table, gone)
            assert row is not None and row["status"] == "deleted" and row["filename"] is None
        (receipt,) = _receipts(north)
        assert receipt["cause"] == "expiry" and receipt["file_ids"] == [str(file_id), str(copy_id)]
        assert (receipt["blobs"], receipt["blobs_removed"]) == (2, 2) and receipt["completed_at"] is not None

    def test_nothing_before_its_time_and_nothing_kept_for_ever(self, north: Tenant, blob_store: BlobStore) -> None:
        soon = _upload(blob_store, north, keep_secs=3600)
        kept = _upload(blob_store, north, keep_secs=None)
        _sweeper(blob_store).run_once()
        assert _must(files_table, soon)["status"] == "ready"
        assert _must(files_table, kept)["expires_at"] is None
        assert _receipts(north) == []

    def test_an_upload_used_recently_is_kept_after_its_last_job(self, north: Tenant, blob_store: BlobStore) -> None:
        file_id, _job_id, _t = _transcribed(blob_store, north)
        _set(files_table, file_id, expires_at=PAST)  # its first expiry passed while the job ran
        report = _sweeper(blob_store).run_once()
        assert report.files == 0 and report.files_kept == 1
        row = _row(files_table, file_id)
        assert row is not None and row["status"] == "ready"
        assert row["expires_at"] > datetime.now(UTC) + timedelta(minutes=59)  # an hour after the job ended

    def test_a_fixed_expiry_does_not_move(self, north: Tenant, blob_store: BlobStore) -> None:
        file_id = _upload(blob_store, north, keep_secs=60, after_use=False)
        helpers.add_recognition_copy(blob_store, north.context, file_id)
        _job(north, file_id)
        helpers.succeed(helpers.claim(), blob_store)
        _set(files_table, file_id, expires_at=PAST)
        assert _sweeper(blob_store).run_once().files == 2
        assert _must(files_table, file_id)["status"] == "deleted"

    def test_a_file_a_job_reads_waits_for_the_job(self, north: Tenant, blob_store: BlobStore) -> None:
        file_id = _upload(blob_store, north, keep_secs=60, after_use=False)
        _job(north, file_id)  # queued
        _set(files_table, file_id, expires_at=PAST)
        report = _sweeper(blob_store).run_once()
        assert (report.files, report.files_kept) == (0, 1)
        row = _row(files_table, file_id)
        assert row is not None and row["status"] == "ready" and row["expires_at"] > datetime.now(UTC)
        assert _receipts(north) == []

    def test_the_recheck_goes_by_the_database_clock(
        self, north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A housekeeper whose clock runs behind the database's still deletes a file the
        database found due, in the same run."""
        from specivo_speech.housekeeper import retention as sweep_module

        helpers.skew_app_clock(monkeypatch, sweep_module, -timedelta(minutes=10))
        file_id = _upload(blob_store, north, keep_secs=60, after_use=False)
        _set(files_table, file_id, expires_at=utc_after(-60))
        report = _sweeper(blob_store).run_once()
        assert (report.files, report.files_kept) == (1, 0)
        assert _must(files_table, file_id)["status"] == "deleted"

    def test_the_wait_for_a_job_goes_by_the_database_clock(
        self, north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A housekeeper whose clock runs hours ahead moves the expiry of a file a job reads
        on by ``IN_USE_DELAY_SECS`` from the database's now, not from its own."""
        from specivo_speech.housekeeper import retention as sweep_module

        helpers.skew_app_clock(monkeypatch, sweep_module, timedelta(hours=3))
        file_id = _upload(blob_store, north, keep_secs=60, after_use=False)
        _job(north, file_id)  # queued
        _set(files_table, file_id, expires_at=utc_after(-60))
        assert _sweeper(blob_store).run_once().files_kept == 1
        delay = timedelta(seconds=sweep_module.IN_USE_DELAY_SECS)
        assert _must(files_table, file_id)["expires_at"] <= helpers.db_now() + delay

    def test_a_derivation_chain(self, north: Tenant, blob_store: BlobStore) -> None:
        """An upload, its recognition audio, a conversion with its own recognition audio, an
        edit: the upload's expiry takes its recognition audio only; each output expires on
        its own with what was made from it for recognition."""
        source = _upload(blob_store, north)
        source_copy = helpers.add_recognition_copy(blob_store, north.context, source)
        converted = _derived(blob_store, north, source, "converted", keep_secs=86400)
        converted_copy = helpers.add_recognition_copy(blob_store, north.context, converted)
        edited = _derived(blob_store, north, source, "edited", keep_secs=86400)
        _set(files_table, source, expires_at=PAST)
        sweeper = _sweeper(blob_store)
        assert sweeper.run_once().files == 2
        left = {_must(files_table, f)["status"] for f in (converted, converted_copy, edited)}
        assert left == {"ready"}
        _set(files_table, converted, expires_at=PAST)
        _set(files_table, edited, expires_at=PAST)
        assert sweeper.run_once().files == 3
        assert _blobs(blob_store, north) == set()
        causes = [(r["cause"], len(r["file_ids"])) for r in _receipts(north)]
        assert sorted(causes) == [("expiry", 1), ("expiry", 2), ("expiry", 2)]
        for f in (source, source_copy, converted, converted_copy, edited):
            assert _must(files_table, f)["status"] == "deleted"

    def test_deleting_a_file_by_the_api_cascades_and_leaves_no_blob(self, north: Tenant, blob_store: BlobStore) -> None:
        source = _upload(blob_store, north)
        helpers.add_recognition_copy(blob_store, north.context, source)
        converted = _derived(blob_store, north, source, "converted", keep_secs=86400)
        helpers.add_recognition_copy(blob_store, north.context, converted)
        with begin(north.context) as conn:
            deletion = deletions.delete_files(conn, north.context, [source], deletions.Asked("api"))
        assert len(deletion.file_ids) == 4
        for key in deletion.keys:
            blob_store.for_tenant(north.context).delete(key)
        assert _blobs(blob_store, north) == set()

    def test_old_tombstones_go_once_nothing_refers_to_them(self, north: Tenant, blob_store: BlobStore) -> None:
        source = _upload(blob_store, north)
        converted = _derived(blob_store, north, source, "converted", keep_secs=86400)
        read = _upload(blob_store, north, keep_secs=60, after_use=False)
        _job(north, read)
        helpers.fail(helpers.claim())
        for f in (source, converted, read):
            _set(files_table, f, expires_at=PAST)
        sweeper = _sweeper(blob_store)
        sweeper.run_once()
        long_ago = datetime.now(UTC) - timedelta(days=400)
        for f in (source, converted, read):
            _set(files_table, f, deleted_at=long_ago)
        assert sweeper.run_once().tombstones == 1  # the conversion; its source next time
        assert sweeper.run_once().tombstones == 1
        assert _row(files_table, source) is None and _row(files_table, converted) is None
        assert _row(files_table, read) is not None  # its job still names it

    def test_tombstones_still_referred_to_never_block_the_others(self, north: Tenant, blob_store: BlobStore) -> None:
        """Batch 1: a tombstone a job still names, older than a free one, is not even a
        candidate, so the free one goes in the same run."""
        named = _upload(blob_store, north, keep_secs=60, after_use=False)
        _job(north, named)
        helpers.fail(helpers.claim())
        free = _upload(blob_store, north, keep_secs=60, after_use=False)
        with begin(north.context) as conn:
            deletions.delete_files(conn, north.context, [named, free], deletions.Asked("api"))
        _set(files_table, named, deleted_at=datetime.now(UTC) - timedelta(days=500))
        _set(files_table, free, deleted_at=datetime.now(UTC) - timedelta(days=400))
        assert _sweeper(blob_store, batch=1).run_once().tombstones == 1
        assert _row(files_table, free) is None and _row(files_table, named) is not None

    def test_a_backlog_larger_than_a_batch_goes_in_one_run(self, north: Tenant, blob_store: BlobStore) -> None:
        uploads = [_upload(blob_store, north) for _ in range(7)]
        for f in uploads:
            _set(files_table, f, expires_at=PAST)
        report = _sweeper(blob_store, batch=2).run_once()
        assert (report.files, report.complete) == (7, True)
        assert _blobs(blob_store, north) == set()

    def test_a_run_stops_at_its_deadline_and_the_next_goes_on(self, north: Tenant, blob_store: BlobStore) -> None:
        uploads = [_upload(blob_store, north) for _ in range(3)]
        for f in uploads:
            _set(files_table, f, expires_at=PAST)
        stop = threading.Event()
        stop.set()  # shutdown: nothing is started
        report = _sweeper(blob_store).run_once(stop)
        assert (report.files, report.complete) == (0, False)
        assert _sweeper(blob_store).run_once().files == 3

    def test_one_file_failing_does_not_stop_the_others(
        self, north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bad, good = _upload(blob_store, north), _upload(blob_store, north)
        for f in (bad, good):
            _set(files_table, f, expires_at=PAST)
        sweeper = _sweeper(blob_store)
        real = sweeper._expire_file

        def flaky(tenant: Any, file_id: uuid.UUID) -> Any:
            if file_id == bad:
                raise RuntimeError("the database went away")
            return real(tenant, file_id)

        monkeypatch.setattr(sweeper, "_expire_file", flaky)
        health: list[bool] = []
        sweeper.on_result = health.append
        report = sweeper.run_once()
        assert (report.files, report.errors, health) == (1, 1, [False])  # counted: the row says error
        assert _must(files_table, good)["status"] == "deleted" and _must(files_table, bad)["status"] == "ready"

    def test_rows_that_fail_never_hold_the_head_of_the_queue(
        self, north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Batch 1: three older files fail on every try; the younger one still goes in
        the same run (rows looked at once are left out of the next query)."""
        bad = [_upload(blob_store, north) for _ in range(3)]
        good = _upload(blob_store, north)
        for i, f in enumerate(bad):
            _set(files_table, f, expires_at=PAST + timedelta(minutes=i))
        _set(files_table, good, expires_at=PAST + timedelta(days=1))
        sweeper = _sweeper(blob_store, batch=1)
        real = sweeper._expire_file

        def flaky(tenant: Any, file_id: uuid.UUID) -> Any:
            if file_id in bad:
                raise RuntimeError("the database went away")
            return real(tenant, file_id)

        monkeypatch.setattr(sweeper, "_expire_file", flaky)
        report = sweeper.run_once()
        assert (report.files, report.errors) == (1, 3)
        assert _must(files_table, good)["status"] == "deleted"


# -- transcripts and job records -----------------------------------------------------


class TestTranscriptAndJobExpiry:
    def test_a_transcript_expires_and_its_blob_goes(self, north: Tenant, blob_store: BlobStore) -> None:
        _file_id, job_id, transcript_id = _transcribed(blob_store, north, transcript_days=2)
        row = _row(transcripts_table, transcript_id)
        assert row is not None
        assert (
            timedelta(days=2) - timedelta(minutes=1)
            < row["expires_at"] - row["created_at"]
            < timedelta(days=2, minutes=1)
        )
        key = row["blob_key"]
        _set(transcripts_table, transcript_id, expires_at=PAST)
        report = _sweeper(blob_store).run_once()
        assert report.transcripts == 1
        assert not blob_store.exists(key)
        row = _row(transcripts_table, transcript_id)
        assert row is not None and (row["deleted_by"], row["deleted_at"] is not None) == ("expiry", True)
        assert row["sha256"] == ""  # the checksum goes with the content
        receipts = [r for r in _receipts(north) if r["transcript_ids"]]
        assert [(r["cause"], r["transcript_ids"], r["job_id"]) for r in receipts] == [
            ("expiry", [str(transcript_id)], None)
        ]
        assert _row(jobs_table, job_id) is not None  # the record has its own expiry

    def test_a_job_record_expires_with_finished_at_and_waits_for_its_transcript(
        self, north: Tenant, blob_store: BlobStore
    ) -> None:
        _file_id, job_id, transcript_id = _transcribed(blob_store, north, job_days=1, transcript_days=30)
        job = _row(jobs_table, job_id)
        assert job is not None and job["expires_at"] - job["finished_at"] == timedelta(days=1)
        _set(jobs_table, job_id, expires_at=PAST)
        sweeper = _sweeper(blob_store)
        assert sweeper.run_once().jobs == 0  # its transcript is kept longer
        _set(transcripts_table, transcript_id, expires_at=PAST)
        report = sweeper.run_once()
        assert (report.transcripts, report.jobs) == (1, 1)
        assert _row(jobs_table, job_id) is None and _row(transcripts_table, transcript_id) is None
        (receipt,) = [r for r in _receipts(north) if r["job_ids"]]
        assert (receipt["cause"], receipt["job_ids"], receipt["blobs"]) == ("expiry", [str(job_id)], 0)

    def test_jobs_kept_for_their_transcript_never_block_the_others(self, north: Tenant, blob_store: BlobStore) -> None:
        """Batch 1: an expired job whose transcript is kept longer, older than a free
        one, is not a candidate; the free one goes."""
        _f, waiting, _t = _transcribed(blob_store, north, transcript_days=300)
        _f2, free, gone = _transcribed(blob_store, north)
        _set(transcripts_table, gone, expires_at=PAST)
        _set(jobs_table, waiting, expires_at=PAST)
        _set(jobs_table, free, expires_at=PAST + timedelta(days=1))
        report = _sweeper(blob_store, batch=1).run_once()
        assert report.jobs == 1
        assert _row(jobs_table, free) is None and _row(jobs_table, waiting) is not None

    def test_every_way_a_job_ends_sets_its_expiry_and_a_retry_clears_it(self, north: Tenant) -> None:
        file_id = new_id()
        with begin(north.context) as conn:
            files.create(conn, north.context, files.NewFile(id=file_id, blob_key="k", size=1, sha256="0" * 64))
        failed = _job(north, file_id, job_days=3)
        helpers.fail(helpers.claim())
        row = _row(jobs_table, failed)
        assert row is not None and row["expires_at"] - row["finished_at"] == timedelta(days=3)
        with begin(north.context) as conn:
            assert jobs.retry(conn, north.context, failed) is not None
        assert _must(jobs_table, failed)["expires_at"] is None
        with begin(north.context) as conn:
            jobs.cancel(conn, north.context, failed)  # out of the queue again
        cancelled = _job(north, file_id, job_days=3)
        with begin(north.context) as conn:
            jobs.cancel(conn, north.context, cancelled)
        assert _must(jobs_table, cancelled)["expires_at"] is not None
        kept = _job(north, file_id, job_days=None)
        with begin(north.context) as conn:
            jobs.cancel(conn, north.context, kept)
        assert _must(jobs_table, kept)["expires_at"] is None
        stopped = _job(north, file_id, job_days=3)
        assert helpers.claim().id == stopped
        with begin(north.context) as conn:
            jobs.cancel(conn, north.context, stopped)  # running: requested
        assert _must(jobs_table, stopped)["expires_at"] is None
        with begin(north.context) as conn:
            assert jobs.end_cancelled(conn, north.context, stopped, worker_id=helpers.WORKER)
        assert _must(jobs_table, stopped)["expires_at"] is not None
        lost = _job(north, file_id, job_days=3)
        assert helpers.claim().id == lost
        _set(jobs_table, lost, lease_expires_at=PAST)
        with begin(north.context) as conn:
            jobs.recover_lease(conn, north.context, lost, max_lease_losses=1, error={"code": "worker_crashed"})
        row = _must(jobs_table, lost)
        assert row["status"] == "failed" and row["expires_at"] - row["finished_at"] == timedelta(days=3)

    def test_only_an_ended_job_may_have_an_expiry(self, north: Tenant) -> None:
        from sqlalchemy.exc import IntegrityError

        file_id = new_id()
        with begin(north.context) as conn:
            files.create(conn, north.context, files.NewFile(id=file_id, blob_key="k", size=1, sha256="0" * 64))
        queued = _job(north, file_id)
        with pytest.raises(IntegrityError, match="ck_jobs_expires_at"):
            _set(jobs_table, queued, expires_at=PAST)

    def test_receipts_expire(self, north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch) -> None:
        helpers.pin_id_clock(monkeypatch, datetime.now(UTC) - timedelta(days=366))
        old = _upload(blob_store, north)
        with begin(north.context) as conn:
            deletions.delete_files(conn, north.context, [old], deletions.Asked("api"))
        monkeypatch.undo()
        recent = _upload(blob_store, north)
        with begin(north.context) as conn:
            deletions.delete_files(conn, north.context, [recent], deletions.Asked("api"))
        assert _sweeper(blob_store).run_once().receipts == 1
        assert [r["file_ids"] for r in _receipts(north)] == [[str(recent)]]


# -- the API -------------------------------------------------------------------------


async def _job_with_transcript(client: AsyncClient, test_settings, **options: Any) -> tuple[dict, uuid.UUID]:
    file = await upload(client)
    resp = await transcribe(client, file["id"], **options)
    assert resp.status_code == 202, resp.text
    claimed = helpers.claim()
    return resp.json(), helpers.succeed(claimed, helpers.store_of(test_settings))


class TestApi:
    async def test_delete_a_transcript(self, client: AsyncClient, test_settings) -> None:
        job, transcript_id = await _job_with_transcript(client, test_settings)
        key = _must(transcripts_table, transcript_id)["blob_key"]
        assert (await client.delete(f"/v1/transcripts/{transcript_id}", headers=other_headers())).status_code == 404
        resp = await client.delete(f"/v1/transcripts/{transcript_id}", headers=auth_headers())
        assert resp.status_code == 204
        assert not helpers.store_of(test_settings).exists(key)
        receipt = (
            await client.get(f"/v1/deletion-receipts/{resp.headers['deletion-receipt']}", headers=auth_headers())
        ).json()
        assert (receipt["cause"], receipt["transcript_ids"], receipt["file_ids"]) == ("api", [str(transcript_id)], [])
        assert (receipt["blobs"], receipt["blobs_removed"]) == (1, 1)
        assert receipt["expires_at"] is not None
        again = await client.delete(f"/v1/transcripts/{transcript_id}", headers=auth_headers())
        assert again.status_code == 204 and "deletion-receipt" not in again.headers
        gone = await client.get(f"/v1/transcripts/{transcript_id}", headers=auth_headers())
        assert error(gone, 410)["code"] == "transcript_deleted"
        of_job = await client.get(f"/v1/jobs/{job['id']}/transcript", headers=auth_headers())
        assert error(of_job, 410)["code"] == "transcript_deleted"
        assert (await client.delete(f"/v1/transcripts/{new_id()}", headers=auth_headers())).status_code == 404

    async def test_an_expired_transcript_is_410(self, client: AsyncClient, test_settings) -> None:
        job, transcript_id = await _job_with_transcript(client, test_settings)
        _set(transcripts_table, transcript_id, expires_at=PAST)
        _sweeper(helpers.store_of(test_settings)).run_once()
        for path in (f"/v1/transcripts/{transcript_id}", f"/v1/jobs/{job['id']}/transcript"):
            assert error(await client.get(path, headers=auth_headers()), 410)["code"] == "transcript_expired"

    async def test_a_job_shows_its_expiry(self, client: AsyncClient, test_settings) -> None:
        job, _t = await _job_with_transcript(client, test_settings, retention={"transcript_days": 3})
        assert job["request"]["expiry"] == {"transcript_days": 3, "output_days": 7, "job_days": 90}
        assert job["expires_at"] is None
        done = (await client.get(f"/v1/jobs/{job['id']}", headers=auth_headers())).json()
        finished = datetime.fromisoformat(done["finished_at"])
        assert datetime.fromisoformat(done["expires_at"]) - finished == timedelta(days=90)

    async def test_transcript_days_beyond_the_cap_is_refused(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], retention={"transcript_days": 366})
        assert field_codes(resp) == [("body", "retention.transcript_days", "out_of_range")]

    async def test_ttl_seconds_fixes_the_expiry_within_the_cap(self, client: AsyncClient) -> None:
        file = await upload(client, ttl_seconds="600")
        expires = datetime.fromisoformat(file["expires_at"])
        assert timedelta(minutes=9) < expires - datetime.fromisoformat(file["created_at"]) < timedelta(minutes=11)
        assert _must(files_table, uuid.UUID(file["id"]))["keep_after_use_secs"] is None
        beyond = await client.post(
            "/v1/files",
            data={"ttl_seconds": str(721 * 3600)},
            files={"file": ("a.mp3", b"x", "audio/mpeg")},
            headers=auth_headers(),
        )
        assert field_codes(beyond) == [("form", "ttl_seconds", "out_of_range")]
        too_short = await client.post(
            "/v1/files",
            data={"ttl_seconds": "59"},
            files={"file": ("a.mp3", b"x", "audio/mpeg")},
            headers=auth_headers(),
        )
        assert field_codes(too_short) == [("form", "ttl_seconds", "out_of_range")]

    async def test_an_expired_fixed_upload_takes_no_new_job(self, client: AsyncClient) -> None:
        file = await upload(client, ttl_seconds="60")
        _set(files_table, uuid.UUID(file["id"]), expires_at=PAST)
        resp = await transcribe(client, file["id"])
        assert error(resp, 409)["code"] == "file_deleted"
        content = await client.get(f"/v1/files/{file['id']}/content", headers=auth_headers())
        assert content.status_code == 409

    async def test_a_fixed_expiry_is_judged_on_the_database_clock(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An API host whose clock runs behind takes no job for a file the database has
        seen expire (the sweep would delete it under the job)."""
        from specivo_speech.api.v1.services import files as files_service

        helpers.skew_app_clock(monkeypatch, files_service, -timedelta(minutes=10))
        file = await upload(client, ttl_seconds="60")
        _set(files_table, uuid.UUID(file["id"]), expires_at=utc_after(-60))
        assert error(await transcribe(client, file["id"]), 409)["code"] == "file_deleted"
        content = await client.get(f"/v1/files/{file['id']}/content", headers=auth_headers())
        assert content.status_code == 409

    async def test_a_tenants_own_periods_apply(self, client: AsyncClient, north: Tenant) -> None:
        with begin() as conn:
            tenants.set_retention(conn, north.id, "transcript_days", 200)
            tenants.set_retention(conn, north.id, "source_hours", 0)  # capped: the cap applies
        file = await upload(client)
        row = _row(files_table, uuid.UUID(file["id"]))
        assert row is not None and row["keep_after_use_secs"] == 720 * 3600
        resp = await transcribe(client, file["id"])
        assert resp.json()["request"]["expiry"]["transcript_days"] == 200


class TestCli:
    def test_set_retention_within_the_cap_and_refuse_beyond(self, north: Tenant, capsys) -> None:
        from specivo_speech.cli.keys import tenants_main

        assert tenants_main(["set", "north", "--transcript-days", "365", "--source-hours", "default"]) == 0
        with begin() as conn:
            assert tenants.get(conn, north.id).retention == {"transcript_days": 365}  # ty: ignore[missing-union-attribute]
        assert tenants_main(["set", "north", "--transcript-days", "366"]) == 1
        assert "at most 365" in capsys.readouterr().err
        assert tenants_main(["set", "north", "--job-days", "0"]) == 1
        assert tenants_main(["set", "north", "--transcript-days", "default"]) == 0
        with begin() as conn:
            assert tenants.get(conn, north.id).retention == {}  # ty: ignore[missing-union-attribute]

    def test_purge_marks_the_tenant(self, north: Tenant) -> None:
        from specivo_speech.cli.keys import tenants_main

        with pytest.raises(SystemExit):
            tenants_main(["purge", "north"])  # --yes is required
        assert tenants_main(["purge", "north", "--yes"]) == 0
        with begin() as conn:
            assert tenants.get(conn, north.id).status == "deleting"  # ty: ignore[missing-union-attribute]
        assert tenants_main(["purge", "north", "--yes"]) == 1


# -- tenant purge --------------------------------------------------------------------


def _counts(tenant_id: uuid.UUID) -> dict[str, int]:
    with guard.unguarded(), begin() as conn:
        return {
            table.name: conn.execute(
                select(func.count()).select_from(table).where(table.c.tenant_id == tenant_id)
            ).scalar_one()
            for table in TENANT_TABLES
        }


async def _populate(client: AsyncClient, test_settings, headers: dict[str, str]) -> None:
    """Files, jobs, transcripts, events, receipts, idempotency keys and a webhook endpoint."""
    from tests.webhooks_kit import register

    file = await upload(client, headers=headers)
    resp = await client.post(
        "/v1/transcriptions",
        json={"file_id": file["id"]},
        headers={**headers, "Idempotency-Key": f"populate-{new_id()}"},
    )
    assert resp.status_code == 202, resp.text
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    gone = await upload(client, headers=headers)
    assert (await client.delete(f"/v1/files/{gone['id']}", headers=headers)).status_code == 204
    await register(client, "http://127.0.0.1:9/hooks", headers=headers)


class TestPurge:
    async def test_a_purge_leaves_nothing_of_the_tenant_and_touches_no_other(
        self, client: AsyncClient, test_settings, north: Tenant, south: Tenant
    ) -> None:
        await _populate(client, test_settings, auth_headers())
        await _populate(client, test_settings, other_headers())
        store = helpers.store_of(test_settings)
        south_rows, south_blobs = _counts(south.id), _blobs(store, south)
        assert _blobs(store, north) and south_blobs
        with begin() as conn:
            assert tenants.mark_deleting(conn, north.id)
        assert (await client.get("/v1/files", headers=auth_headers())).status_code == 401  # keys stop at once
        report = _sweeper(store).run_once()
        assert report.tenants_purged == 1 and report.failed_steps == []
        left = {name: n for name, n in _counts(north.id).items() if n}
        assert set(left) <= {"usage_records", "deletion_receipts"} and left["deletion_receipts"] == 1
        assert _blobs(store, north) == set()
        (receipt,) = _receipts(north)
        assert receipt["cause"] == "purge" and receipt["counts"]["files"] >= 2 and receipt["counts"]["api_keys"] == 2
        with begin() as conn:
            row = tenants.get(conn, north.id)
        assert row is not None and (row.status, row.name) == ("deleted", f"deleted-{north.id}")
        assert _counts(south.id) == south_rows and _blobs(store, south) == south_blobs
        assert (await client.get("/v1/files", headers=other_headers())).status_code == 200
        assert _sweeper(store).run_once().tenants_purged == 0  # done once

    def test_rows_written_by_a_request_in_flight_go_too(self, north: Tenant, blob_store: BlobStore) -> None:
        """A request past its key check when the purge began writes after it: the next
        sweep deletes its row and blob, with a second purge receipt."""
        _upload(blob_store, north)
        with begin() as conn:
            tenants.mark_deleting(conn, north.id)
        sweeper = _sweeper(blob_store)
        assert sweeper.run_once().tenants_purged == 1
        late = _upload(blob_store, north)  # the in-flight upload commits now
        _job(north, late)  # and its job: queued for good, the tenant is not active
        report = sweeper.run_once()
        assert report.failed_steps == [] and report.files == 0
        assert _row(files_table, late) is None and _blobs(blob_store, north) == set()
        left = {name: n for name, n in _counts(north.id).items() if n}
        assert set(left) <= {"usage_records", "deletion_receipts"}
        assert [r["cause"] for r in _receipts(north)] == ["purge", "purge"]
        assert (report.leftovers, report.tenants_purged) == (1, 0)
        assert sweeper.run_once().leftovers == 0  # nothing left

    def test_the_leftover_check_runs_until_one_ran_long_enough_after_the_purge(
        self, north: Tenant, blob_store: BlobStore
    ) -> None:
        """A housekeeper down for days still makes the check, then settles the tenant."""
        from specivo_speech.store.tables import tenants as tenants_table

        with begin() as conn:
            tenants.mark_deleting(conn, north.id)
        sweeper = _sweeper(blob_store)
        sweeper.run_once()
        with begin() as conn:
            assert [p.id for p in tenants.unsettled(conn)] == [north.id]  # too soon to settle
        _set(tenants_table, north.id, updated_at=datetime.now(UTC) - timedelta(days=3))
        late = _upload(blob_store, north)  # written while no housekeeper ran
        assert sweeper.run_once().leftovers == 1
        assert _row(files_table, late) is None
        with begin() as conn:
            assert tenants.unsettled(conn) == []
        assert _must(tenants_table, north.id)["purge_settled"] is True

    def test_the_leftover_check_settles_on_the_database_clock(
        self, north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A housekeeper whose clock runs behind settles a tenant purged long enough ago
        by the database's clock (the one ``purged_at`` was written by)."""
        from specivo_speech.housekeeper import purge as purge_module
        from specivo_speech.store.tables import tenants as tenants_table

        helpers.skew_app_clock(monkeypatch, purge_module, -timedelta(hours=1))
        with begin() as conn:
            tenants.mark_deleting(conn, north.id)
        sweeper = _sweeper(blob_store)
        sweeper.run_once()
        _set(tenants_table, north.id, updated_at=utc_after(-(purge_module.LEFTOVER_SECS + 60)))
        sweeper.run_once()
        with begin() as conn:
            assert tenants.unsettled(conn) == []

    @pytest.mark.parametrize("blob_store", [pytest.param("s3", marks=pytest.mark.s3)], indirect=True)
    def test_a_purge_on_s3(self, north: Tenant, south: Tenant, blob_store: BlobStore) -> None:
        _transcribed(blob_store, north)
        kept = _upload(blob_store, south)
        with begin() as conn:
            tenants.mark_deleting(conn, north.id)
        assert _sweeper(blob_store).run_once().tenants_purged == 1
        assert _blobs(blob_store, north) == set()
        assert len(_blobs(blob_store, south)) == 1 and _row(files_table, kept) is not None

    def test_a_purge_waits_for_running_jobs(self, north: Tenant, blob_store: BlobStore) -> None:
        file_id = _upload(blob_store, north)
        helpers.add_recognition_copy(blob_store, north.context, file_id)
        running = _job(north, file_id)
        assert helpers.claim().id == running
        queued = _job(north, file_id)
        with begin() as conn:
            tenants.mark_deleting(conn, north.id)
        sweeper = _sweeper(blob_store)
        assert sweeper.run_once().tenants_purged == 0
        assert _must(jobs_table, queued)["status"] == "cancelled"
        assert _must(jobs_table, running)["cancel_requested"]
        assert _blobs(blob_store, north)  # nothing deleted yet
        with begin(north.context) as conn:
            jobs.end_cancelled(conn, north.context, running, worker_id=helpers.WORKER)
        assert sweeper.run_once().tenants_purged == 1
        assert _blobs(blob_store, north) == set()


# -- two housekeepers ------------------------------------------------------------------


def test_two_housekeepers_at_once_delete_each_row_once(north: Tenant, blob_store: BlobStore) -> None:
    uploads = [_upload(blob_store, north) for _ in range(12)]
    _file, _job_id, transcript_id = _transcribed(blob_store, north)
    ended = [_transcribed(blob_store, north)[1:] for _ in range(4)]
    for f in uploads:
        _set(files_table, f, expires_at=PAST)
    _set(transcripts_table, transcript_id, expires_at=PAST)
    for job_id, its_transcript in ended:
        _set(transcripts_table, its_transcript, expires_at=PAST)
        _set(jobs_table, job_id, expires_at=PAST)
    sweepers = [_sweeper(blob_store, batch=5), _sweeper(blob_store, batch=5)]
    reports: list[Any] = []
    start = threading.Barrier(2)

    def run(sweeper: RetentionSweeper) -> None:
        start.wait()
        reports.extend(sweeper.run_once() for _ in range(3))

    threads = [threading.Thread(target=run, args=(s,)) for s in sweepers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert all(not r.failed_steps for r in reports)
    assert sum(r.files for r in reports) == 12 and sum(r.transcripts for r in reports) == 5
    assert sum(r.jobs for r in reports) == 4
    assert all(_row(jobs_table, job_id) is None for job_id, _t in ended)
    receipts = _receipts(north)
    assert sorted(f for r in receipts for f in r["file_ids"]) == sorted(str(f) for f in uploads)
    assert sum(len(r["transcript_ids"]) for r in receipts) == 5
    assert sorted(j for r in receipts for j in r["job_ids"]) == sorted(str(j) for j, _t in ended)
    left = _blobs(blob_store, north)
    assert not {blob_keys.file_content(north.context, f) for f in uploads} & left
    assert blob_keys.transcript(north.context, transcript_id) not in left
    assert blob_keys.file_content(north.context, _file) in left  # not expired
    with begin(north.context) as conn:
        assert transcripts.get(conn, north.context, transcript_id).deleted_by == "expiry"  # ty: ignore[missing-union-attribute]


def test_every_deletion_cause_has_its_receipt(north: Tenant, blob_store: BlobStore) -> None:
    """``api``, ``delete_source``, ``retention``, ``job_delete`` and ``expiry`` for files,
    transcripts and job records; ``purge`` for a tenant."""
    by_api = _upload(blob_store, north)
    with begin(north.context) as conn:
        deletions.delete_files(conn, north.context, [by_api], deletions.Asked("api"))
    _f, job_id, transcript_id = _transcribed(blob_store, north)
    with begin(north.context) as conn:
        deletions.delete_transcripts(conn, north.context, [transcript_id], deletions.Asked("api"))
    for cause in ("delete_source", "retention", "job_delete"):
        other = _upload(blob_store, north)
        with begin(north.context) as conn:
            deletions.delete_files(conn, north.context, [other], deletions.Asked(cause, job_id=job_id))
    expired = _upload(blob_store, north)
    _set(files_table, expired, expires_at=PAST)
    _f2, _j2, expiring = _transcribed(blob_store, north)
    _set(transcripts_table, expiring, expires_at=PAST)
    _set(jobs_table, job_id, expires_at=PAST)
    _sweeper(blob_store).run_once()
    kinds = {(r["cause"], bool(r["file_ids"]), bool(r["transcript_ids"]), bool(r["job_ids"])) for r in _receipts(north)}
    assert kinds == {
        ("api", True, False, False),
        ("api", False, True, False),
        ("delete_source", True, False, False),
        ("retention", True, False, False),
        ("job_delete", True, False, False),
        ("expiry", True, False, False),
        ("expiry", False, True, False),
        ("expiry", False, False, True),
    }
    with begin() as conn:
        tenants.mark_deleting(conn, north.id)
    _sweeper(blob_store).run_once()
    assert [r["cause"] for r in _receipts(north)] == ["purge"]
