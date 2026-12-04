"""The blob sweep on the test database, against both blob stores."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from specivo_speech.blob import keys
from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.sweep import BlobSweeper
from specivo_speech.core.ids import new_id
from specivo_speech.queue.recovery import Periodic
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, jobs
from tests import helpers
from tests.conftest import Tenant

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
        return jobs.create(conn, tenant.context, jobs.NewJob(id=new_id(), request=request, input_file_id=file_id)).id


def _orphan(tenant: Tenant, store: BlobStore) -> str:
    key = keys.file_content(tenant.context, new_id())
    store.put_bytes(key, b"left behind")
    return key


def _keys(store: BlobStore) -> set[str]:
    return {info.key for info in store.list("t/")}


def test_orphans_go_and_wanted_blobs_stay(north: Tenant, blob_store: BlobStore) -> None:
    kept_file, kept_key = _stored_file(north, blob_store)
    orphan = _orphan(north, blob_store)
    # A file whose content was released, but whose blob removal failed.
    released, released_key = _stored_file(north, blob_store)
    with begin() as conn:
        files.mark_deleted(conn, north.context, released)
    # A transcript whose row went with its job (ON DELETE CASCADE).
    finished = _job(north, kept_file)
    helpers.succeed(helpers.claim(), blob_store, {"segments": []})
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
    transcript_id = helpers.succeed(helpers.claim(), blob_store, {"segments": []})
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


def test_one_failing_delete_does_not_stop_the_others(
    north: Tenant, blob_store: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck, *others = sorted(_orphan(north, blob_store) for _ in range(3))
    real = type(blob_store)._delete

    def delete(self, key: str) -> None:
        if key == stuck:
            raise OSError("permission denied")
        real(self, key)

    monkeypatch.setattr(type(blob_store), "_delete", delete)
    report = _sweeper(blob_store).run_once()
    assert (report.orphans_deleted, report.errors) == (2, 1)
    assert _keys(blob_store) == {stuck}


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


# --- the housekeeping loop's periodic tasks ------------------------------------------------


def test_a_periodic_task_runs_on_its_interval_and_survives_errors() -> None:
    runs: list[float] = []

    def task() -> None:
        runs.append(1)
        raise RuntimeError("store unreachable")

    periodic = Periodic("blob sweep", every_secs=10, run=task, first_after_secs=5)
    periodic.start(now=100)
    for now in (101, 105, 106, 114, 115):
        periodic.run_if_due(now)
    assert len(runs) == 2  # at 105 and 115


def test_the_daemon_schedules_the_sweep_unless_it_is_off(tmp_path) -> None:
    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.core.settings import DaemonSettings
    from specivo_speech.workers.daemon_main import _housekeeping_tasks

    store = LocalBlobStore(tmp_path)
    (task,) = _housekeeping_tasks(DaemonSettings(BLOB_SWEEP_SECS=600), store)
    assert (task.name, task.every_secs, task.first_after_secs) == ("blob sweep", 600, 60)
    assert _housekeeping_tasks(DaemonSettings(BLOB_SWEEP_SECS=0), store) == []
