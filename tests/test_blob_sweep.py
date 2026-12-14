"""The blob sweep on the test database, against both blob stores."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from specivo_speech.blob import keys
from specivo_speech.blob.base import BlobNotFound, BlobStore
from specivo_speech.blob.sweep import BlobSweeper, SweepLoop
from specivo_speech.core.ids import new_id
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, jobs
from tests import helpers
from tests.conftest import Tenant

# Also run through PgBouncer (make test-pgbouncer).
pytestmark = pytest.mark.pgbouncer

GRACE = 3600.0


def _later() -> datetime:
    """A clock past the grace period of everything stored now."""
    return datetime.now(UTC) + timedelta(seconds=GRACE * 2)


def _sweeper(store: BlobStore, batch: int = 100, clock=_later) -> BlobSweeper:
    return BlobSweeper(store, grace_secs=GRACE, batch=batch, clock=clock)


def _stored_file(tenant: Tenant, store: BlobStore, with_blob: bool = True) -> tuple[uuid.UUID, str]:
    file_id = new_id()
    key = keys.file_content(tenant.context, file_id)
    if with_blob:
        store.put_bytes(key, b"spoken words")
    with begin() as conn:
        files.create(conn, tenant.context, files.NewFile(id=file_id, blob_key=key, size=12, sha256="0" * 64))
    return file_id, key


def _job(tenant: Tenant, file_id: uuid.UUID) -> uuid.UUID:
    request = {"model": "whisper-small", "retention": {"source": "keep"}}
    with begin() as conn:
        return jobs.create(
            conn,
            tenant.context,
            jobs.NewJob(id=new_id(), request=request, input_file_id=file_id, pool="inference", trace_parent=None),
        ).id


def _orphan(tenant: Tenant, store: BlobStore) -> str:
    key = keys.file_content(tenant.context, new_id())
    store.put_bytes(key, b"left behind")
    return key


def _keys(store: BlobStore) -> set[str]:
    return {info.key for info in store.list("t/")}


def test_what_a_crashed_fetch_attempt_left_goes(north: Tenant, blob_store: BlobStore) -> None:
    """Each attempt of a fetch by URL has a key of its own; the row names the one that won."""
    tenant = north.context
    kept_id, waiting_id = new_id(), new_id()
    won, lost = keys.file_content(tenant, kept_id, new_id()), keys.file_content(tenant, kept_id, new_id())
    waiting = keys.file_content(tenant, waiting_id, new_id())
    for key in (won, lost, waiting):
        blob_store.put_bytes(key, b"spoken words")
    with begin() as conn:
        files.create(conn, tenant, files.NewFile(id=kept_id, blob_key=won, size=12, sha256="0" * 64))
        files.create_pending(conn, tenant, files.NewPendingFile(id=waiting_id))
    assert _sweeper(blob_store, clock=lambda: datetime.now(UTC)).run_once().orphans_deleted == 0  # in flight
    assert _keys(blob_store) == {won, lost, waiting}
    report = _sweeper(blob_store).run_once()
    assert (report.orphans_deleted, report.unknown, report.missing) == (2, 0, [])
    assert _keys(blob_store) == {won}


def test_orphans_go_and_wanted_blobs_stay(north: Tenant, blob_store: BlobStore) -> None:
    kept_file, kept_key = _stored_file(north, blob_store)
    orphan = _orphan(north, blob_store)
    # A file whose content was released, but whose blob removal failed.
    released, released_key = _stored_file(north, blob_store)
    with begin() as conn:
        files.mark_deleted(conn, north.context, released)
    # A transcript whose row went with its job (ON DELETE CASCADE).
    finished = _job(north, kept_file)
    helpers.succeed(helpers.claim(), blob_store, ())
    (transcript_key,) = {k for k in _keys(blob_store) if "/transcripts/" in k}
    with begin() as conn:
        jobs.delete(conn, north.context, finished)
    # Work files: of a running job (kept), of a job that is gone (deleted).
    running = _job(north, kept_file)
    helpers.claim()
    running_work = f"{keys.tenant_prefix(north.context)}work/{running}/audio.flac"
    gone_work = f"{keys.tenant_prefix(north.context)}work/{new_id()}/audio.flac"
    unknown = f"{keys.tenant_prefix(north.context)}misc/notes"
    for key in (running_work, gone_work, unknown):
        blob_store.put_bytes(key, b"x")

    report = _sweeper(blob_store).run_once()

    assert _keys(blob_store) == {kept_key, running_work, unknown}
    assert {orphan, released_key, transcript_key, gone_work}.isdisjoint(_keys(blob_store))
    assert (report.orphans_deleted, report.unknown, report.errors, report.missing) == (4, 1, 0, [])


def test_young_blobs_without_a_row_wait_for_the_grace_period(north: Tenant, blob_store: BlobStore) -> None:
    orphan = _orphan(north, blob_store)
    report = _sweeper(blob_store, clock=lambda: datetime.now(UTC)).run_once()
    assert (report.young, report.orphans_deleted) == (1, 0)
    assert blob_store.exists(orphan)


def test_rows_without_a_blob_are_reported_not_changed(
    north: Tenant, blob_store: BlobStore, caplog: pytest.LogCaptureFixture
) -> None:
    missing, _ = _stored_file(north, blob_store, with_blob=False)
    _stored_file(north, blob_store)
    caplog.set_level("WARNING")
    report = _sweeper(blob_store).run_once()
    assert report.missing == [("file", missing)]
    assert report.rows_checked == 2
    with begin() as conn:
        row = files.get(conn, north.context, missing)
    assert row is not None and row.status == "ready"
    assert any(str(missing) in r.getMessage() and "missing" in r.getMessage() for r in caplog.records)


def test_a_missing_transcript_blob_is_reported(north: Tenant, blob_store: BlobStore) -> None:
    file_id, _ = _stored_file(north, blob_store)
    _job(north, file_id)
    transcript_id = helpers.succeed(helpers.claim(), blob_store, ())
    for key in [k for k in _keys(blob_store) if "/transcripts/" in k]:
        blob_store.delete(key)
    assert _sweeper(blob_store).run_once().missing == [("transcript", transcript_id)]


def test_each_run_is_bounded_and_the_next_continues(north: Tenant, blob_store: BlobStore) -> None:
    orphans = {_orphan(north, blob_store) for _ in range(5)}
    sweeper = _sweeper(blob_store, batch=2)
    deleted = [sweeper.run_once().orphans_deleted for _ in range(3)]
    assert deleted == [2, 2, 1]
    assert orphans.isdisjoint(_keys(blob_store))
    # Through the listing: the next run starts over.
    new = _orphan(north, blob_store)
    assert sweeper.run_once().orphans_deleted == 1 and not blob_store.exists(new)


def test_row_checks_are_bounded_and_continue(north: Tenant, blob_store: BlobStore) -> None:
    missing = [_stored_file(north, blob_store, with_blob=False)[0] for _ in range(3)]
    sweeper = _sweeper(blob_store, batch=2)
    first, second = sweeper.run_once(), sweeper.run_once()
    assert [m[1] for m in first.missing + second.missing] == missing


def test_a_store_error_ends_the_run(north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch) -> None:
    first, stuck, last = sorted(_orphan(north, blob_store) for _ in range(3))
    real = type(blob_store)._delete

    def delete(self, key: str) -> None:
        if key == stuck:
            raise OSError("store unreachable")
        real(self, key)

    monkeypatch.setattr(type(blob_store), "_delete", delete)
    report = _sweeper(blob_store).run_once()
    assert (report.orphans_deleted, report.errors, report.ended) == (1, 1, "store error")
    assert _keys(blob_store) == {stuck, last}
    assert report.rows_checked == 0  # nothing after the error


def test_a_blob_already_gone_is_not_an_error(
    north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(2):
        _orphan(north, blob_store)

    def delete(self, key: str) -> None:
        raise BlobNotFound(key)

    monkeypatch.setattr(type(blob_store), "_delete", delete)
    report = _sweeper(blob_store).run_once()
    assert (report.errors, report.ended) == (0, None)


def test_every_tenant_is_swept_in_its_own_scope(north: Tenant, south: Tenant, blob_store: BlobStore) -> None:
    north_kept = _stored_file(north, blob_store)[1]
    south_kept = _stored_file(south, blob_store)[1]
    orphans = {_orphan(north, blob_store), _orphan(south, blob_store)}
    # South's blob under north's file id is still south's orphan: rows are looked up per tenant.
    parsed = keys.parse(north_kept)
    assert parsed is not None
    squatter = keys.file_content(south.context, parsed.id)
    blob_store.put_bytes(squatter, b"x")
    report = _sweeper(blob_store).run_once()
    assert report.orphans_deleted == 3
    assert _keys(blob_store) == {north_kept, south_kept}
    assert orphans.isdisjoint(_keys(blob_store))


def test_incomplete_writes_are_removed(blob_store: BlobStore, db) -> None:
    from tests.test_blob_contract import _start_incomplete_write

    _start_incomplete_write(blob_store)
    assert _sweeper(blob_store).run_once().incomplete_removed == 1


def test_a_database_error_skips_the_run_without_deleting(
    north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan = _orphan(north, blob_store)

    def broken(*args, **kwargs):
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(files, "live_blob_keys", broken)
    report = _sweeper(blob_store).run_once()
    assert report.errors >= 1 and report.orphans_deleted == 0
    assert blob_store.exists(orphan)


def test_incomplete_writes_are_bounded_by_the_batch(blob_store: BlobStore, db) -> None:
    from tests.test_blob_contract import _start_incomplete_write

    for _ in range(3):
        _start_incomplete_write(blob_store)
    sweeper = _sweeper(blob_store, batch=2)
    assert [sweeper.run_once().incomplete_removed for _ in range(3)] == [2, 1, 0]


def test_a_key_outside_the_layout_warns_once(
    north: Tenant, blob_store: BlobStore, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.blob import sweep

    monkeypatch.setattr(sweep, "_warned_unknown", False)
    for name in ("misc/a", "misc/b"):
        blob_store.put_bytes(f"{keys.tenant_prefix(north.context)}{name}", b"x")
    with caplog.at_level("DEBUG", logger="daemon.blob_sweep"):
        assert _sweeper(blob_store).run_once().unknown == 2
        _sweeper(blob_store).run_once()
    levels = [r.levelname for r in caplog.records if "outside the layout" in r.getMessage()]
    assert levels == ["WARNING", "DEBUG", "DEBUG", "DEBUG"]


# --- limits of a run ---------------------------------------------------------------------------


class _Ticks:
    """A clock past the grace period that moves one second per reading."""

    def __init__(self) -> None:
        self.now = _later()

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


def test_the_time_budget_ends_a_run(north: Tenant, blob_store: BlobStore) -> None:
    for _ in range(5):
        _orphan(north, blob_store)
    sweeper = BlobSweeper(blob_store, grace_secs=GRACE, batch=100, max_secs=6, clock=_Ticks())
    report = sweeper.run_once()
    assert report.ended == "budget"
    assert 0 < report.orphans_deleted < 5
    assert sweeper.run_once().orphans_deleted > 0  # the next run goes on


def test_a_stop_ends_a_run_between_items(north: Tenant, blob_store: BlobStore) -> None:
    import threading

    _orphan(north, blob_store)
    stop = threading.Event()
    stop.set()
    report = _sweeper(blob_store).run_once(stop)
    assert (report.ended, report.orphans_deleted) == ("stopped", 0)


# --- the sweep thread ----------------------------------------------------------------------------


class _SlowStore:
    """Wraps a store; ``list`` blocks until released, as a stalled endpoint would."""

    def __init__(self, store: BlobStore) -> None:
        import threading

        self._store = store
        self.entered = threading.Event()
        self.release = threading.Event()

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def sweep_incomplete(self, older_than, limit):
        return 0

    def list(self, prefix, *, start_after=None):
        self.entered.set()
        self.release.wait(10)
        return self._store.list(prefix, start_after=start_after)


def test_lease_recovery_runs_while_a_sweep_is_stuck(north: Tenant, blob_store: BlobStore) -> None:
    from specivo_speech.queue import recovery
    from specivo_speech.queue.config import QueueConfig

    slow = _SlowStore(blob_store)
    loop = SweepLoop(_sweeper(slow), every_secs=3600).start()  # ty: ignore[invalid-argument-type]
    keeper = recovery.LeaseRecovery(QueueConfig(sweep_secs=0.05)).start()
    try:
        assert slow.entered.wait(5)
        before = keeper.sweeps
        deadline = time.monotonic() + 5
        while keeper.sweeps < before + 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert keeper.sweeps >= before + 3
    finally:
        keeper.stop()
        slow.release.set()
        assert loop.stop(5)
    assert loop.runs == 1


def test_a_second_daemon_skips_the_interval(north: Tenant, blob_store: BlobStore) -> None:
    orphan = _orphan(north, blob_store)
    first, second = SweepLoop(_sweeper(blob_store), 3600), SweepLoop(_sweeper(blob_store), 3600)
    assert first.lease.try_take()
    try:
        assert second.run_now() is None
        assert (second.runs, second.skipped) == (0, 1)
        assert blob_store.exists(orphan)
    finally:
        first.lease.release()
    report = second.run_now()
    assert report is not None and report.orphans_deleted == 1
    assert not second.lease.held  # released after the run
    assert first.lease.try_take()  # and free for the others
    first.lease.release()


def test_stop_ends_the_thread_before_its_first_run(blob_store: BlobStore) -> None:
    loop = SweepLoop(_sweeper(blob_store), every_secs=3600, first_after_secs=3600).start()
    assert loop.stop(5)
    assert loop.runs == 0


def test_the_housekeeper_builds_the_sweep_unless_it_is_off(tmp_path) -> None:
    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.core.settings import HousekeeperSettings
    from specivo_speech.housekeeper.main import _blob_sweep

    store = LocalBlobStore(tmp_path)
    loop = _blob_sweep(HousekeeperSettings(BLOB_SWEEP_SECS=600, BLOB_SWEEP_MAX_SECS=30), store)
    assert (loop.every_secs, loop.first_after_secs, loop.sweeper.max_secs) == (600, 60, 30)
    assert _blob_sweep(HousekeeperSettings(BLOB_SWEEP_SECS=0), store) is None
