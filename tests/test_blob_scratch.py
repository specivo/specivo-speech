"""Scratch directories of the daemons (``blob/scratch.py``)."""

from __future__ import annotations

import os
import shutil
import stat
import time
import types
import uuid
from pathlib import Path

import pytest

from specivo_speech.blob import scratch
from specivo_speech.core.ids import new_id


def test_each_worker_gets_its_own_private_directory(tmp_path: Path) -> None:
    worker = new_id()
    directory = scratch.worker_dir(tmp_path / "scratch", worker)
    assert directory == tmp_path / "scratch" / str(worker)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert scratch.worker_dir(tmp_path / "scratch", worker) == directory  # again: no error


def test_directories_of_workers_that_no_longer_run_are_removed(tmp_path: Path) -> None:
    live, gone = new_id(), new_id()
    for worker in (live, gone):
        (scratch.worker_dir(tmp_path, worker) / "blob-1.tmp").write_bytes(b"half a copy")
    other = tmp_path / "not-a-worker"
    other.mkdir()
    upper = tmp_path / str(uuid.uuid4()).upper()  # not the form the daemons write
    upper.mkdir()
    (tmp_path / str(new_id())).write_bytes(b"a file, not a directory")

    assert scratch.remove_stale(tmp_path, {live}) == 1
    assert (tmp_path / str(live) / "blob-1.tmp").exists()
    assert not (tmp_path / str(gone)).exists()
    assert other.exists() and upper.exists()


def test_a_scratch_directory_that_cannot_be_read_is_named(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    base = tmp_path / "scratch"
    base.write_bytes(b"not a directory")
    assert scratch.remove_stale(base, set()) == 0
    assert f"the scratch directory {base}: NotADirectoryError (ENOTDIR)" in caplog.text


def test_a_recent_directory_is_left_alone(tmp_path: Path) -> None:
    """A worker registered a moment ago may not be in the live list yet."""
    fresh, old = new_id(), new_id()
    for worker in (fresh, old):
        scratch.worker_dir(tmp_path, worker)
    past = time.time() - 600
    os.utime(tmp_path / str(old), (past, past))
    assert scratch.remove_stale(tmp_path, set(), min_age_secs=300) == 1
    assert (tmp_path / str(fresh)).exists() and not (tmp_path / str(old)).exists()


def test_a_directory_removed_meanwhile_is_no_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gone = new_id()
    scratch.worker_dir(tmp_path, gone)
    calls: list[str] = []

    def raced(target: str, onexc=None) -> None:
        # Never patch the shared ``shutil`` module itself: a fake that calls
        # ``shutil.rmtree`` would then call itself without end.
        calls.append(target)
        assert len(calls) == 1, "rmtree called again"
        shutil.rmtree(target)  # another daemon was first
        raise FileNotFoundError(target)

    monkeypatch.setattr(scratch, "shutil", types.SimpleNamespace(rmtree=raced))
    assert scratch.remove_stale(tmp_path, set()) == 0
    assert calls == [str(tmp_path / str(gone))] and not (tmp_path / str(gone)).exists()


def test_a_missing_base_is_nothing_to_remove(tmp_path: Path) -> None:
    assert scratch.remove_stale(tmp_path / "missing", set()) == 0


def test_the_daemon_cleans_up_and_uses_its_own_directory(db, tmp_path: Path) -> None:
    from specivo_speech.core.settings import DaemonSettings
    from specivo_speech.queue.config import QueueConfig
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import workers
    from specivo_speech.workers.daemon_main import _scratch_dir

    def register(state: str) -> uuid.UUID:
        worker = new_id()
        with begin() as conn:
            workers.register(conn, workers.NewWorker(id=worker, kind="inference", host="h", version="1", state=state))
        scratch.worker_dir(tmp_path, worker)
        return worker

    running, _stopped, unknown = register("idle"), register("stopped"), new_id()
    scratch.worker_dir(tmp_path, unknown)
    me = new_id()
    settings = DaemonSettings(SCRATCH_DIR=str(tmp_path))
    old = time.time() - 3600  # untouched for longer than a lease
    for entry in tmp_path.iterdir():
        os.utime(entry, (old, old))
    mine = _scratch_dir(settings, QueueConfig(), me)
    assert mine == str(tmp_path / str(me))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([str(running), str(me)])
