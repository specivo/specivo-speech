"""The batch worker on the store, with a fake model manager (no engine, no GPU)."""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from specivo_speech.core.errors import SourceMissing
from specivo_speech.core.ids import new_id
from specivo_speech.queue import claims
from specivo_speech.registry import model_registry as reg
from specivo_speech.store import blob_keys, guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, job_events, jobs, workers
from specivo_speech.store.tables import outbox_events, transcripts, usage_records
from specivo_speech.store.tables import workers as workers_table
from specivo_speech.workers import transcribe_job
from specivo_speech.workers.daemon import Worker
from specivo_speech.workers.transcribe_job import Dirs
from tests.conftest import Tenant


class FakeManager:
    def __init__(self, fail: BaseException | None = None) -> None:
        self.fail = fail
        self.loaded: str | None = None
        self._device, self._compute_type = "cpu", "int8"
        self.released = 0

    def ensure(self, model_id: str) -> reg.ModelSpec:
        spec = reg.get(model_id)
        assert spec is not None
        self.loaded = model_id
        return spec

    def transcribe(self, model_id, filepath, language, diarize_method) -> dict:
        if self.fail is not None:
            raise self.fail
        assert Path(filepath).read_bytes() == b"spoken words"
        segment = {"start": 0.0, "end": 1.5, "text": " Good morning."}
        return {
            "result": {"segments": [segment]},
            "detected_language": "en",
            "model_name": model_id,
            "duration_secs": 1.5,
        }

    def current_id(self) -> str | None:
        return self.loaded

    def release(self) -> None:
        self.loaded = None
        self.released += 1


@pytest.fixture(autouse=True)
def _no_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo_speech.media import probe

    monkeypatch.setattr(probe, "duration_seconds", lambda path: 1.5)


@pytest.fixture
def dirs(tmp_path: Path) -> Dirs:
    return Dirs(uploads=tmp_path / "uploads", transcripts=tmp_path / "transcripts")


def _worker(dirs: Dirs, manager: FakeManager | None = None, **kw) -> Worker:
    worker_id = new_id()
    with begin() as conn:
        workers.register(conn, workers.NewWorker(id=worker_id, kind="inference", host="node-1", version="0.1.0"))
    config = claims.RecoveryConfig(heartbeat_secs=0.05, stale_secs=30, backoff_secs=60, sweep_every_secs=0)
    return Worker(worker_id=worker_id, manager=manager or FakeManager(), dirs=dirs, recovery=config, **kw)


def _submit(tenant: Tenant, dirs: Dirs, request: dict | None = None, max_attempts: int = 3) -> uuid.UUID:
    file_id = new_id()
    key = blob_keys.file_content(tenant.context, file_id)
    path = blob_keys.local_path(dirs.uploads, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"spoken words")
    req = {"model": "whisper-small", "language": "th", "no_diarize": True, "retention": {"source": "delete_on_success"}}
    with begin() as conn:
        files.create(conn, tenant.context, files.NewFile(id=file_id, blob_key=key, size=12, sha256="0" * 64))
        job = jobs.create(
            conn,
            tenant.context,
            jobs.NewJob(id=new_id(), request=request or req, input_file_id=file_id, max_attempts=max_attempts),
        )
    return job.id


def _job(tenant: Tenant, job_id: uuid.UUID):
    with begin() as conn:
        return jobs.get(conn, tenant.context, job_id)


def _kinds(tenant: Tenant, job_id: uuid.UUID) -> list[str]:
    with begin() as conn:
        return [e.kind for e in reversed(job_events.list_for_job(conn, tenant.context, job_id))]


def _table(table):
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


def test_a_job_runs_to_success(north: Tenant, dirs: Dirs) -> None:
    job_id = _submit(north, dirs)
    worker = _worker(dirs)
    assert worker.round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.claimed_by, job.lease_expires_at) == ("succeeded", None, None)
    assert job.result["model"] == "whisper-small" and job.result["language"] == "th"
    assert _kinds(north, job_id) == ["claimed", "transcribing", "succeeded"]
    (transcript,) = _table(transcripts)
    stored = json.loads(blob_keys.local_path(dirs.transcripts, transcript["blob_key"]).read_text())
    assert stored["segments"][0]["text"] == "Good morning."
    assert transcript["segment_count"] == 1 and transcript["duration_ms"] == 1500
    (usage,) = _table(usage_records)
    assert (usage["kind"], usage["audio_ms"], usage["model_id"]) == ("transcription", 1500, "whisper-small")
    assert [e["type"] for e in _table(outbox_events)] == ["job.succeeded"]
    # retention delete_on_success: the source content is gone, its row is a tombstone
    with begin() as conn:
        source = files.get(conn, north.context, job.input_file_id)
    assert source is not None and source.status == "deleted"
    assert not any(p.is_file() for p in dirs.uploads.rglob("*"))
    assert list(dirs.uploads.glob("t/*/files/*")) == []  # nor its files/<id>/ directory
    (row,) = _table(workers_table)
    assert (row["state"], row["current_job_id"], row["models"]) == ("idle", None, ["whisper-small"])


def test_the_source_stays_when_retention_says_keep(north: Tenant, dirs: Dirs) -> None:
    job_id = _submit(north, dirs, {"model": "whisper-small", "retention": {"source": "keep"}})
    _worker(dirs).round(threading.Event())
    assert _job(north, job_id).status == "succeeded"
    assert any(p.is_file() for p in dirs.uploads.rglob("*"))


def test_a_failure_is_retried_later(north: Tenant, dirs: Dirs) -> None:
    job_id = _submit(north, dirs)
    failing = FakeManager(fail=RuntimeError("out of memory while loading /models/secret-weights.bin"))
    _worker(dirs, failing).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.error["code"]) == ("queued", 1, "transcription_failed")
    # the client sees a fixed message; the exception's text stays in the server log
    assert job.error["message"] == claims.GENERIC_FAILURE[1]
    assert "secret-weights" not in json.dumps(job.error)
    assert _kinds(north, job_id)[-1] == "retry_scheduled"
    assert _table(transcripts) == []


def test_a_missing_source_fails_at_once(north: Tenant, dirs: Dirs) -> None:
    job_id = _submit(north, dirs)
    for path in dirs.uploads.rglob("*"):
        if path.is_file():
            path.unlink()
    _worker(dirs).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.error["code"], job.error["retryable"]) == ("failed", "source_missing", False)
    assert job.error["message"] == "The uploaded media is no longer available."


def test_client_errors_have_codes_and_fixed_messages() -> None:
    from specivo_speech.core.errors import UnsupportedInput

    assert claims.client_error(SourceMissing("/data/t/x/content gone"))["code"] == "source_missing"
    assert claims.client_error(UnsupportedInput("ffmpeg said /x"))["code"] == "unsupported_input"
    assert claims.client_error(reg.ComboError("bad"))["code"] == "invalid_request"
    detail = claims.client_error(MemoryError("CUDA out of memory on host gpu-7"))
    assert detail == {"code": "transcription_failed", "message": "The transcription failed.", "retryable": True}


def test_a_lost_claim_drops_the_result(north: Tenant, dirs: Dirs, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = _submit(north, dirs)
    worker = _worker(dirs)
    real = transcribe_job._finish

    def finish_after_losing(conn, job, worker_id, transcript, facts):
        # another worker took the job meanwhile
        real(conn, job, uuid.UUID(int=1), transcript, facts)

    monkeypatch.setattr(transcribe_job, "_finish", finish_after_losing)
    worker.round(threading.Event())
    assert _job(north, job_id).status == "running"
    assert _table(transcripts) == []
    assert not any(p.is_file() for p in dirs.transcripts.rglob("*"))


def test_a_job_deleted_while_running_is_a_lost_claim(
    north: Tenant, dirs: Dirs, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The finish updates the job first: no foreign key error, no traceback, nothing written."""
    job_id = _submit(north, dirs)
    worker = _worker(dirs)
    real = transcribe_job._finish

    def delete_then_finish(conn, job, worker_id, transcript, facts):
        with guard.unguarded(), begin() as other:
            from sqlalchemy import delete

            from specivo_speech.store.tables import jobs as jobs_table

            other.execute(delete(jobs_table).where(jobs_table.c.id == job.id))
        real(conn, job, worker_id, transcript, facts)

    monkeypatch.setattr(transcribe_job, "_finish", delete_then_finish)
    caplog.set_level("INFO")
    worker.round(threading.Event())
    assert _job(north, job_id) is None
    assert _table(transcripts) == _table(usage_records) == _table(outbox_events) == []
    assert any("no longer ours" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if r.levelname == "ERROR" or r.exc_info]


def test_a_broken_connection_at_the_finish_keeps_the_transcript(
    north: Tenant, dirs: Dirs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the finish committed is unknown: the transcript blob stays (the row may point to it)."""
    from sqlalchemy.exc import DBAPIError

    _submit(north, dirs)

    def broken(conn, job, worker_id, transcript, facts):
        raise DBAPIError("COMMIT", {}, Exception("server closed the connection"), connection_invalidated=True)

    monkeypatch.setattr(transcribe_job, "_finish", broken)
    worker = _worker(dirs)
    worker.round(threading.Event())
    assert len([p for p in dirs.transcripts.rglob("*.json")]) == 1


def test_a_failed_finish_removes_the_transcript(north: Tenant, dirs: Dirs, monkeypatch: pytest.MonkeyPatch) -> None:
    _submit(north, dirs)

    def refused(conn, job, worker_id, transcript, facts):
        raise RuntimeError("constraint violated")

    monkeypatch.setattr(transcribe_job, "_finish", refused)
    _worker(dirs).round(threading.Event())
    assert list(dirs.transcripts.rglob("*.json")) == []


def test_releasing_the_source_never_fails_a_succeeded_job(
    north: Tenant, dirs: Dirs, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    job_id = _submit(north, dirs)

    def broken(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(blob_keys, "remove_local", broken)
    caplog.set_level("WARNING")
    _worker(dirs).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.error) == ("succeeded", None)
    assert any("could not be released" in r.getMessage() for r in caplog.records)


def test_the_sweep_writes_events_per_tenant(north: Tenant, south: Tenant, dirs: Dirs) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from specivo_speech.store.tables import jobs as jobs_table

    ids = {t.name: _submit(t, dirs) for t in (north, south)}
    gone = _worker(dirs)
    assert gone.claim() is not None and gone.claim() is not None
    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    _worker(dirs).sweep()
    assert _kinds(north, ids["north"]) == ["claimed", "recovered"]
    assert _kinds(south, ids["south"]) == ["claimed", "recovered"]


def test_the_sweep_returns_jobs_of_a_stopped_worker(north: Tenant, dirs: Dirs) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from specivo_speech.store.tables import jobs as jobs_table

    job_id = _submit(north, dirs)
    gone = _worker(dirs)
    assert gone.claim() is not None
    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    fresh = _worker(dirs)
    fresh.round(threading.Event())
    assert _job(north, job_id).status == "succeeded"
    assert _kinds(north, job_id) == ["claimed", "recovered", "claimed", "transcribing", "succeeded"]


def test_heartbeat_extends_the_lease_and_notices_a_loss(north: Tenant, dirs: Dirs) -> None:
    _submit(north, dirs)
    worker = _worker(dirs)
    job = worker.claim()
    assert job is not None
    beat = claims.Heartbeat(north.context, job.id, worker.worker_id, claims.RecoveryConfig(stale_secs=900))
    beat.beat()
    assert (beat.beats, beat.lost) == (1, False)
    assert _job(north, job.id).lease_expires_at > job.lease_expires_at
    lost = claims.Heartbeat(north.context, job.id, uuid.UUID(int=1), claims.RecoveryConfig())
    lost.beat()
    assert lost.lost


def test_an_unrecorded_failure_is_recorded_when_the_database_is_back(
    north: Tenant, dirs: Dirs, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _submit(north, dirs)
    worker = _worker(dirs, FakeManager(fail=RuntimeError("boom")))
    real = Worker.record_failure
    calls = {"n": 0}

    def flaky(self, job, error):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("SELECT 1", {}, Exception("server closed the connection"))
        return real(self, job, error)

    monkeypatch.setattr(Worker, "record_failure", flaky)
    worker.round(threading.Event())
    assert worker.unrecorded is not None and _job(north, job_id).status == "running"
    worker.idle_sleep = 0
    worker.round(threading.Event())
    assert worker.unrecorded is None
    assert _job(north, job_id).status in ("queued", "running", "failed")
    assert "retry_scheduled" in _kinds(north, job_id)


def test_the_model_is_released_after_idle_time(north: Tenant, dirs: Dirs) -> None:
    manager = FakeManager()
    manager.loaded = "whisper-small"
    worker = _worker(dirs, manager, idle_unload_secs=0.01, idle_sleep=0)
    worker.last_work = 0
    worker.round(threading.Event())
    assert manager.released == 1
    (row,) = _table(workers_table)
    assert row["models"] == []


def test_the_loop_waits_when_the_database_is_unreachable(dirs: Dirs, db, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _worker(dirs, reconnect_delay=0.01)
    stop = threading.Event()
    attempts = {"n": 0}

    def down(self, shutdown):
        attempts["n"] += 1
        if attempts["n"] >= 3:
            stop.set()
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(Worker, "round", down)
    worker.run(stop)
    assert attempts["n"] == 3
