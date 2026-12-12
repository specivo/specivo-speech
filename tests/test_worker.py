"""The batch worker on the store, with a fake model pool (no model, no GPU)."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.local import LocalBlobStore
from specivo_speech.core.errors import SourceMissing
from specivo_speech.core.ids import new_id
from specivo_speech.pipeline.planner import InvalidPlan
from specivo_speech.queue import claims, failures, recovery
from specivo_speech.queue.config import QueueConfig
from specivo_speech.registry.catalogue import UnknownModel
from specivo_speech.stages.errors import StageStopped
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, job_events, jobs, workers
from specivo_speech.store.tables import outbox_events, transcripts, usage_records
from specivo_speech.store.tables import workers as workers_table
from specivo_speech.transcript import storage
from specivo_speech.transcript.v1 import Transcript
from specivo_speech.workers import inference, transcribe_job
from specivo_speech.workers.daemon import Worker
from specivo_speech.workers.steps import LostClaim
from tests import helpers
from tests.conftest import Tenant
from tests.fake_host import FakeHost


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return LocalBlobStore(tmp_path / "blobs")


def _keys(blobs: BlobStore, part: str) -> list[str]:
    """Stored keys whose path has ``/<part>/`` (``files``, ``transcripts``)."""
    return [info.key for info in blobs.list("t/") if f"/{part}/" in info.key]


def _worker(blobs: BlobStore, manager: FakeHost | None = None, **kw) -> Worker:
    worker_id = new_id()
    with begin() as conn:
        workers.register(conn, workers.NewWorker(id=worker_id, kind="inference", host="node-1", version="0.1.0"))
    config = kw.pop("config", None) or QueueConfig(
        heartbeat_secs=0.05, lease_secs=30, backoff_secs=60, poll_secs=0.01, shutdown_grace_secs=5
    )
    return Worker(worker_id=worker_id, manager=manager or FakeHost(), blobs=blobs, config=config, **kw)


def _request(retention: str = "delete_on_success", language: str = "th", **settings: object) -> dict:
    """A job's request as the API stores it (every default resolved)."""
    return {
        "transcription": {
            "language": language,
            "models": {"recognition": "whisper-small"},
            "word_timings": "preferred",
            "diarization": {"mode": "off"},
            "retention": {"source": retention},
            **settings,
        }
    }


def _submit(
    tenant: Tenant,
    blobs: BlobStore,
    request: dict | None = None,
    max_attempts: int = 3,
    trace_parent: str | None = None,
) -> uuid.UUID:
    file_id = new_id()
    key = blob_keys.file_content(tenant.context, file_id)
    blobs.put_bytes(key, b"spoken words")
    req = _request()
    with begin() as conn:
        files.create(conn, tenant.context, files.NewFile(id=file_id, blob_key=key, size=12, sha256="0" * 64))
    helpers.add_recognition_copy(blobs, tenant.context, file_id)
    with begin() as conn:
        job = jobs.create(
            conn,
            tenant.context,
            jobs.NewJob(
                id=new_id(),
                request=request or req,
                plan=helpers.plan_of(request or req),
                input_file_id=file_id,
                max_attempts=max_attempts,
                pool="inference",
                trace_parent=trace_parent,
            ),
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


def test_a_job_runs_to_success(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    worker = _worker(blobs)
    assert worker.round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.claimed_by, job.lease_expires_at) == ("succeeded", None, None)
    assert job.result["model"] == "whisper-small" and job.result["language"] == "th"
    # voice activity, recognition and the planned Thai aligner (whisper-small times no words)
    assert _kinds(north, job_id) == ["claimed", *["stage_started", "stage_finished"] * 3, "succeeded"]
    assert job.plan is not None and job.plan["stages"]["alignment"]["models"] == {"th": "wav2vec2-large-xlsr-53-th"}
    (transcript,) = _table(transcripts)
    stored = storage.decode(blobs.read_bytes(transcript["blob_key"]))
    assert stored["segments"][0]["text"] == "Good morning."
    # the written document is a version 1 transcript, true to the run
    document = Transcript.model_validate(stored)
    assert (document.format, document.version, document.job_id) == ("speech-transcript", 1, job_id)
    assert str(document.id) == str(transcript["id"]) and document.source.file_id == job.input_file_id
    assert document.request["models"] == {"recognition": "whisper-small"}
    assert document.segments[0].confidence is None  # never derived from log probabilities
    assert document.segments[0].word_timings == "aligned"  # the aligner timed the words
    stages = {s.stage: s for s in document.stages}  # from the job's stage records
    assert list(stages) == ["vad", "language_id", "recognition", "alignment", "diarization", "punctuation"]
    assert (stages["recognition"].status, stages["recognition"].model) == ("ok", "whisper-small")
    assert stages["diarization"].reason == "not_requested" and document.speakers == []
    assert document.segments[0].language == "en"  # what the (fake) recogniser reported for the segment
    assert transcript["segment_count"] == 1 and transcript["duration_ms"] == 1500
    (usage,) = _table(usage_records)
    assert (usage["kind"], usage["audio_ms"], usage["model_id"]) == ("transcription", 1500, "whisper-small")
    # job.succeeded, then file.deleted of the source the job's retention removed
    assert [e["type"] for e in _table(outbox_events)] == ["job.succeeded", "file.deleted"]
    # retention delete_on_success: the source content is gone, its row is a tombstone
    with begin() as conn:
        source = files.get(conn, north.context, job.input_file_id)
    assert source is not None and source.status == "deleted"
    assert _keys(blobs, "files") == []
    (row,) = _table(workers_table)
    assert (row["state"], row["current_job_id"], row["models"]) == ("idle", None, ["whisper-small"])


def test_the_source_stays_when_retention_says_keep(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs, _request(retention="keep"))
    _worker(blobs).round(threading.Event())
    assert _job(north, job_id).status == "succeeded"
    assert len(_keys(blobs, "files")) == 2  # the source and its recognition audio


def test_a_failure_is_retried_later(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    failing = FakeHost(fail=RuntimeError("out of memory while loading /models/secret-weights.bin"))
    _worker(blobs, failing).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.error["code"]) == ("queued", 1, "transcription_failed")
    # the client sees a fixed message; the exception's text stays in the server log
    assert job.error["message"] == failures.GENERIC_FAILURE[1]
    assert "secret-weights" not in json.dumps(job.error)
    assert _kinds(north, job_id)[-1] == "retry_scheduled"
    assert _table(transcripts) == []


def test_a_job_runs_on_either_blob_store(north: Tenant, blob_store: BlobStore) -> None:
    """Input materialised for the engine (a copy from S3, removed after), transcript
    stored, source released: the bucket or directory keeps only the transcript."""
    job_id = _submit(north, blob_store)
    assert _worker(blob_store).round(threading.Event())
    assert _job(north, job_id).status == "succeeded"
    (transcript,) = _table(transcripts)
    assert storage.decode(blob_store.read_bytes(transcript["blob_key"]))["segments"][0]["text"] == "Good morning."
    assert [info.key for info in blob_store.list("t/")] == [transcript["blob_key"]]
    assert blob_store.scratch_dir is not None and list(blob_store.scratch_dir.iterdir()) == []


def test_a_missing_source_fails_at_once_on_either_store(north: Tenant, blob_store: BlobStore) -> None:
    job_id = _submit(north, blob_store)
    for key in _keys(blob_store, "files"):
        blob_store.delete(key)
    worker = _worker(blob_store)
    worker.round(threading.Event())  # the copy's content is gone: back to the media pool
    assert (_job(north, job_id).status, _job(north, job_id).pool) == ("queued", "media")
    worker.round(threading.Event())  # and the upload's too
    assert _job(north, job_id).error["code"] == "source_missing"


def test_a_missing_source_fails_at_once(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    for key in _keys(blobs, "files"):
        blobs.delete(key)
    worker = _worker(blobs)
    for _ in range(2):  # inference hands it to media (copy gone), media finds no upload
        worker.round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.error["code"], job.error["retryable"]) == ("failed", "source_missing", False)
    assert job.error["message"] == "The uploaded media is no longer available."


def test_client_errors_have_codes_and_fixed_messages() -> None:
    from specivo_speech.core.errors import UnsupportedInput

    assert failures.client_error(SourceMissing("/data/t/x/content gone"))["code"] == "source_missing"
    assert failures.client_error(UnsupportedInput("ffmpeg said /x"))["code"] == "unsupported_input"
    assert failures.client_error(UnknownModel("whisper-gone"))["code"] == "invalid_request"
    assert failures.client_error(InvalidPlan("no plan"))["code"] == "invalid_request"
    detail = failures.client_error(MemoryError("CUDA out of memory on host gpu-7"))
    assert detail == {"code": "transcription_failed", "message": "The transcription failed.", "retryable": True}


def test_a_value_the_database_refuses_is_not_retried() -> None:
    from sqlalchemy.exc import DataError

    refused = DataError("INSERT ...", None, ValueError("NUL character"))
    assert failures.client_error(refused) == {
        "code": "transcription_failed",
        "message": "The transcription failed.",
        "retryable": False,
    }


def test_a_lost_claim_drops_the_result(north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = _submit(north, blobs)
    worker = _worker(blobs)
    real = transcribe_job._finish

    def finish_after_losing(conn, job, worker_id, transcript, facts):
        # another worker took the job meanwhile
        real(conn, job, uuid.UUID(int=1), transcript, facts)

    monkeypatch.setattr(transcribe_job, "_finish", finish_after_losing)
    worker.round(threading.Event())
    assert _job(north, job_id).status == "running"
    assert _table(transcripts) == []
    assert _keys(blobs, "transcripts") == []


def test_a_job_deleted_while_running_is_a_lost_claim(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The finish updates the job first: no foreign key error, no traceback, nothing written."""
    job_id = _submit(north, blobs)
    worker = _worker(blobs)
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
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the finish committed is unknown: the transcript blob stays (the row may point to it)."""
    from sqlalchemy.exc import DBAPIError

    _submit(north, blobs)

    def broken(conn, job, worker_id, transcript, facts):
        raise DBAPIError("COMMIT", {}, Exception("server closed the connection"), connection_invalidated=True)

    monkeypatch.setattr(transcribe_job, "_finish", broken)
    worker = _worker(blobs)
    worker.round(threading.Event())
    assert len(_keys(blobs, "transcripts")) == 1


def test_a_failed_finish_removes_the_transcript(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _submit(north, blobs)

    def refused(conn, job, worker_id, transcript, facts):
        raise RuntimeError("constraint violated")

    monkeypatch.setattr(transcribe_job, "_finish", refused)
    _worker(blobs).round(threading.Event())
    assert _keys(blobs, "transcripts") == []


def test_releasing_the_source_never_fails_a_succeeded_job(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    job_id = _submit(north, blobs)

    def broken(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(LocalBlobStore, "_delete", broken)
    caplog.set_level("WARNING")
    _worker(blobs).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.error) == ("succeeded", None)
    # The source is deleted all the same; its content is left to the blob sweep.
    assert any("Could not remove a blob" in r.getMessage() for r in caplog.records)
    with begin() as conn:
        source = files.get(conn, north.context, job.input_file_id)
    assert source is not None and source.status == "deleted"


def _expire_all_leases() -> None:
    from sqlalchemy import update

    from specivo_speech.store.tables import jobs as jobs_table
    from specivo_speech.store.types import utc_after

    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).values(lease_expires_at=utc_after(-1)))


def _recover_by_sweep() -> None:
    """Expire the leases and sweep, again if a running heartbeat extended one in between."""
    for _ in range(50):
        _expire_all_leases()
        if recovery.recover_expired_leases(max_lease_losses=3):
            return
    raise AssertionError("no lease recovered")


def _give_to_another_worker(job_id: uuid.UUID) -> None:
    from sqlalchemy import update

    from specivo_speech.store.tables import jobs as jobs_table

    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).where(jobs_table.c.id == job_id).values(claimed_by=new_id()))


def test_the_sweep_writes_events_per_tenant(north: Tenant, south: Tenant, blobs: BlobStore) -> None:
    ids = {t.name: _submit(t, blobs) for t in (north, south)}
    gone = _worker(blobs)
    assert claims.claim(gone.worker_id, gone.config) is not None
    assert claims.claim(gone.worker_id, gone.config) is not None
    _expire_all_leases()
    assert len(recovery.recover_expired_leases(max_lease_losses=3)) == 2
    assert _kinds(north, ids["north"]) == ["claimed", "lease_lost"]
    assert _kinds(south, ids["south"]) == ["claimed", "lease_lost"]


def test_a_job_of_a_dead_worker_runs_again_and_spends_no_attempt(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    gone = _worker(blobs)
    assert claims.claim(gone.worker_id, gone.config) is not None
    _expire_all_leases()
    recovery.recover_expired_leases(max_lease_losses=3)
    _worker(blobs).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.lease_losses) == ("succeeded", 0, 1)
    assert _kinds(north, job_id) == [
        "claimed",
        "lease_lost",
        "claimed",
        *["stage_started", "stage_finished"] * 3,
        "succeeded",
    ]


def test_lease_recovery_sweeps_in_the_background(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    gone = _worker(blobs)
    assert claims.claim(gone.worker_id, gone.config) is not None
    _expire_all_leases()
    keeper = recovery.LeaseRecovery(QueueConfig(sweep_secs=0.05)).start()
    try:
        deadline = time.monotonic() + 5
        while _job(north, job_id).status != "queued" and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        keeper.stop()
    assert _job(north, job_id).status == "queued" and keeper.sweeps >= 1


def test_heartbeat_extends_the_lease_and_notices_a_loss(north: Tenant, blobs: BlobStore) -> None:
    _submit(north, blobs)
    worker = _worker(blobs)
    job = claims.claim(worker.worker_id, worker.config)
    assert job is not None
    beat = claims.Heartbeat(north.context, job.id, worker.worker_id, QueueConfig(lease_secs=900))
    assert beat.beat()
    assert (beat.beats, beat.lost.is_set()) == (1, False)
    assert _job(north, job.id).lease_expires_at > job.lease_expires_at
    lost = claims.Heartbeat(north.context, job.id, uuid.UUID(int=1), QueueConfig())
    assert not lost.beat()
    assert lost.lost.is_set()


def test_the_heartbeat_stops_after_the_lease_is_lost(north: Tenant, blobs: BlobStore) -> None:
    _submit(north, blobs)
    worker = _worker(blobs)
    job = claims.claim(worker.worker_id, worker.config)
    assert job is not None
    with claims.Heartbeat(north.context, job.id, worker.worker_id, QueueConfig(heartbeat_secs=0.02)) as beat:
        time.sleep(0.15)
        assert beat.beats >= 2 and beat.running
        _give_to_another_worker(job.id)  # as if its lease ran out and another worker took it
        assert beat.lost.wait(2)
        seen = _table(workers_table)[0]["heartbeat_at"]
        time.sleep(0.1)
        beats = beat.beats  # the lease is no longer extended
        time.sleep(0.1)
        assert beat.beats == beats
        # the worker itself stays alive while a dropped job runs on
        assert _table(workers_table)[0]["heartbeat_at"] > seen


def test_without_the_database_for_a_whole_lease_the_lease_is_presumed_lost(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _submit(north, blobs)
    worker = _worker(blobs)
    job = claims.claim(worker.worker_id, worker.config)
    assert job is not None
    beat = claims.Heartbeat(north.context, job.id, worker.worker_id, QueueConfig(lease_secs=0.2, heartbeat_secs=0.1))

    def down(*args, **kwargs):
        raise OperationalError("UPDATE", {}, Exception("connection refused"))

    monkeypatch.setattr(jobs, "extend_lease", down)
    assert beat.beat() is True  # a short outage: keep going
    time.sleep(0.25)
    assert beat.beat() is False and beat.lost.is_set()


def test_an_unrecorded_failure_is_recorded_when_the_database_is_back(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _submit(north, blobs)
    worker = _worker(blobs, FakeHost(fail=RuntimeError("boom")))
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
    worker.round(threading.Event())
    assert worker.unrecorded is None
    assert _job(north, job_id).status in ("queued", "running", "failed")
    assert "retry_scheduled" in _kinds(north, job_id)


def test_the_claim_carries_the_loaded_models(blobs: BlobStore, monkeypatch: pytest.MonkeyPatch, db) -> None:
    manager = FakeHost()
    manager.loaded = "gigaam-v4-ctc"
    seen: list[Any] = []
    monkeypatch.setattr("specivo_speech.queue.claims.claim", lambda wid, config, held=(), turns=None: seen.append(held))
    _worker(blobs, manager).round(threading.Event())
    assert seen == [["gigaam-v4-ctc"]]


def test_idle_models_are_unloaded_between_jobs(north: Tenant, blobs: BlobStore) -> None:
    manager = FakeHost()
    manager.loaded = "whisper-small"
    worker = _worker(blobs, manager, idle_unload_secs=0.01)
    worker.round(threading.Event())
    assert manager.released == 1
    (row,) = _table(workers_table)
    assert row["models"] == []


def test_the_loop_waits_when_the_database_is_unreachable(blobs: BlobStore, db, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _worker(blobs, reconnect_delay=0.01)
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


# --- stopping: lease loss, shutdown, hand-back ---------------------------------------


def _run_round(worker: Worker, shutdown: threading.Event) -> threading.Thread:
    thread = threading.Thread(target=worker.round, args=(shutdown,))
    thread.start()
    return thread


def test_a_lost_lease_stops_the_job_at_its_next_safe_point(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    hold = threading.Event()
    manager = FakeHost(hold_load=hold)
    worker = _worker(blobs, manager)
    round_ = _run_round(worker, threading.Event())
    assert manager.loading.wait(5)
    _recover_by_sweep()  # handed on while the model loads
    time.sleep(0.3)  # the heartbeat finds out
    hold.set()
    round_.join(5)
    assert not round_.is_alive()
    assert manager.transcriptions == 0  # stopped before the transcription
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.lease_losses, job.handbacks) == ("queued", 0, 1, 0)
    assert _table(transcripts) == []


def test_a_result_after_a_lost_lease_is_dropped(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    hold = threading.Event()
    manager = FakeHost(hold_transcribe=hold)
    worker = _worker(blobs, manager)
    round_ = _run_round(worker, threading.Event())
    assert manager.transcribing.wait(5)
    _recover_by_sweep()
    other = claims.claim(new_id(), worker.config)  # another worker has it now
    assert other is not None and other.id == job_id
    hold.set()
    round_.join(5)
    assert _job(north, job_id).claimed_by == other.claimed_by
    assert _table(transcripts) == [] and _keys(blobs, "transcripts") == []


def test_shutdown_lets_a_job_finish_within_the_grace_period(north: Tenant, blobs: BlobStore) -> None:
    # Recognition is the last stage that runs (no alignment): no safe point after it.
    job_id = _submit(north, blobs, _request(word_timings="off"))
    hold = threading.Event()
    manager = FakeHost(hold_transcribe=hold)
    worker = _worker(blobs, manager)
    shutdown = threading.Event()
    round_ = _run_round(worker, shutdown)
    assert manager.transcribing.wait(5)
    shutdown.set()
    time.sleep(0.3)
    hold.set()  # finishes well within the 5 s grace
    round_.join(5)
    job = _job(north, job_id)
    assert (job.status, job.handbacks, worker.abandoned) == ("succeeded", 0, False)


def test_shutdown_hands_back_a_job_that_does_not_finish_in_time(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs, max_attempts=1)
    hold = threading.Event()
    manager = FakeHost(hold_transcribe=hold)
    config = QueueConfig(heartbeat_secs=0.05, lease_secs=30, poll_secs=0.01, shutdown_grace_secs=0.3)
    worker = _worker(blobs, manager, config=config)
    shutdown = threading.Event()
    round_ = _run_round(worker, shutdown)
    assert manager.transcribing.wait(5)
    shutdown.set()
    round_.join(5)
    assert not round_.is_alive() and worker.abandoned
    job = _job(north, job_id)
    assert (job.status, job.claimed_by, job.attempts, job.handbacks, job.error) == ("queued", None, 0, 1, None)
    assert _kinds(north, job_id)[-1] == "handed_back"
    hold.set()  # the abandoned thread ends; its result is dropped (the job is not ours)
    assert worker.abandoned_thread is not None and worker.abandoned_thread.join(5)
    assert _job(north, job_id).status == "queued" and _table(transcripts) == []


def test_shutdown_during_the_model_load_hands_back_before_transcribing(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    hold = threading.Event()
    manager = FakeHost(hold_load=hold)
    worker = _worker(blobs, manager)
    shutdown = threading.Event()
    round_ = _run_round(worker, shutdown)
    assert manager.loading.wait(5)
    shutdown.set()
    time.sleep(0.3)
    hold.set()
    round_.join(5)
    assert manager.transcriptions == 0 and not worker.abandoned
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.handbacks) == ("queued", 0, 1)


def test_after_shutdown_nothing_is_claimed(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    shutdown = threading.Event()
    shutdown.set()
    assert _worker(blobs).round(shutdown) is False
    assert _job(north, job_id).status == "queued"


def test_two_workers_never_run_the_same_job(north: Tenant, south: Tenant, blobs: BlobStore) -> None:
    ids = [_submit(north if i % 2 else south, blobs, _request(retention="keep")) for i in range(8)]
    pair = [_worker(blobs), _worker(blobs)]
    stop = threading.Event()

    def loop(worker: Worker) -> None:
        while not stop.is_set():
            worker.round(stop)

    threads = [threading.Thread(target=loop, args=(w,)) for w in pair]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and {(_job(north, i) or _job(south, i)).status for i in ids} != {"succeeded"}:
        time.sleep(0.05)
    stop.set()
    for t in threads:
        t.join(5)
    events = {i: _kinds(north, i) or _kinds(south, i) for i in ids}
    assert all(kinds.count("claimed") == 1 and kinds[-1] == "succeeded" for kinds in events.values())
    assert len(_table(transcripts)) == 8


def test_a_lease_without_a_successful_beat_counts_as_lost(north: Tenant, blobs: BlobStore) -> None:
    """Also while a beat hangs: the supervisor's check does not wait for the beat."""
    _submit(north, blobs)
    worker = _worker(blobs)
    job = claims.claim(worker.worker_id, worker.config)
    assert job is not None
    beat = claims.Heartbeat(north.context, job.id, worker.worker_id, QueueConfig(lease_secs=0.2, heartbeat_secs=0.1))
    assert not beat.is_lost()
    time.sleep(0.25)  # no beat ran (as if one were stuck on a dead socket)
    assert beat.is_lost() and not beat.lost.is_set()


def test_the_supervisor_stops_the_job_when_the_lease_check_says_lost() -> None:
    from specivo_speech.workers.supervisor import LEASE_LOST, Ending, Grace, JobThread, supervise

    def job(stop) -> None:
        while not stop.is_set():
            time.sleep(0.01)
        stop.check()

    thread = JobThread(job, "job-test")
    thread.start()
    lost_after = time.monotonic() + 0.3
    ending = supervise(
        thread, lambda: LEASE_LOST if time.monotonic() > lost_after else None, threading.Event(), Grace(5)
    )
    assert ending is Ending.FINISHED and thread.stop.reason == LEASE_LOST


def _held_finish(monkeypatch: pytest.MonkeyPatch, hold: threading.Event, started: threading.Event) -> None:
    real = transcribe_job._write_transcript

    def slow_write(*args, **kwargs):
        started.set()
        hold.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(transcribe_job, "_write_transcript", slow_write)


def test_a_finishing_job_gets_the_finish_grace(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _submit(north, blobs)
    hold, finishing = threading.Event(), threading.Event()
    _held_finish(monkeypatch, hold, finishing)
    config = QueueConfig(heartbeat_secs=0.05, poll_secs=0.01, shutdown_grace_secs=0.2, finish_grace_secs=5)
    worker = _worker(blobs, config=config)
    shutdown = threading.Event()
    round_ = _run_round(worker, shutdown)
    assert finishing.wait(5)
    shutdown.set()
    time.sleep(0.6)  # past the shutdown grace, inside the finish grace
    hold.set()
    round_.join(5)
    assert (_job(north, job_id).status, worker.abandoned) == ("succeeded", False)


def test_the_finish_grace_is_bounded(north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = _submit(north, blobs)
    hold, finishing = threading.Event(), threading.Event()
    _held_finish(monkeypatch, hold, finishing)
    config = QueueConfig(heartbeat_secs=0.05, poll_secs=0.01, shutdown_grace_secs=0.1, finish_grace_secs=0.3)
    worker = _worker(blobs, config=config)
    shutdown = threading.Event()
    round_ = _run_round(worker, shutdown)
    assert finishing.wait(5)
    shutdown.set()
    round_.join(5)
    assert worker.abandoned
    assert (_job(north, job_id).status, _job(north, job_id).handbacks) == ("queued", 1)
    hold.set()
    assert worker.abandoned_thread is not None and worker.abandoned_thread.join(5)
    assert _table(transcripts) == []


def test_a_second_signal_hands_back_at_once(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    hold = threading.Event()
    manager = FakeHost(hold_transcribe=hold)
    worker = _worker(blobs, manager)  # 5 s grace
    shutdown = threading.Event()
    round_ = _run_round(worker, shutdown)
    assert manager.transcribing.wait(5)
    shutdown.set()
    worker.hurry.set()
    began = time.monotonic()
    round_.join(5)
    assert time.monotonic() - began < 2 and worker.abandoned
    assert _job(north, job_id).handbacks == 1
    hold.set()


def test_a_lost_lease_after_the_transcription_writes_nothing(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _submit(north, blobs)
    hold = threading.Event()
    manager = FakeHost(hold_transcribe=hold)
    worker = _worker(blobs, manager)
    written: list[object] = []
    monkeypatch.setattr(transcribe_job, "_write_transcript", lambda *a, **k: written.append(a))
    round_ = _run_round(worker, threading.Event())
    assert manager.transcribing.wait(5)
    _give_to_another_worker(job_id)
    time.sleep(0.4)  # the heartbeat and the supervisor notice
    hold.set()
    round_.join(5)
    assert written == []


def test_a_failure_that_cannot_be_recorded_hands_the_job_back(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _submit(north, blobs)
    worker = _worker(blobs, FakeHost(fail=RuntimeError("boom")))

    def broken(self, job, error):
        raise RuntimeError("check constraint violated")

    monkeypatch.setattr(Worker, "record_failure", broken)
    worker.round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.handbacks, worker.unrecorded) == ("queued", 1, None)
    assert _table(workers_table)[0]["state"] == "idle"


def test_a_pending_failure_is_written_or_handed_back_at_exit(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_submit(north, blobs) for _ in range(2)]
    worker = _worker(blobs)
    first = claims.claim(worker.worker_id, worker.config)
    assert first is not None
    worker.unrecorded = (first, RuntimeError("boom"))
    worker.finish_pending()
    assert _job(north, first.id).status == "queued" and _job(north, first.id).attempts == 1
    second = claims.claim(worker.worker_id, QueueConfig())
    assert second is not None and second.id in ids

    def down(self, job, error):
        raise OperationalError("UPDATE", {}, Exception("connection refused"))

    monkeypatch.setattr(Worker, "record_failure", down)
    worker.unrecorded = (second, RuntimeError("boom"))
    worker.finish_pending()
    job = _job(north, second.id)
    assert (job.status, job.attempts, job.handbacks, worker.unrecorded) == ("queued", 0, 1, None)


# --- cancel -------------------------------------------------------------------------------


def _cancel(tenant: Tenant, job_id: uuid.UUID) -> str:
    with begin() as conn:
        found = jobs.cancel(conn, tenant.context, job_id)
    assert found is not None
    return found[0]


def _run_in_background(worker: Worker) -> threading.Thread:
    thread = threading.Thread(target=worker.round, args=(threading.Event(),))
    thread.start()
    return thread


def test_a_cancel_stops_a_running_job_at_its_next_safe_point(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs, _request(retention="keep"))
    hold = threading.Event()
    manager = FakeHost(hold_load=hold)
    thread = _run_in_background(_worker(blobs, manager))
    assert manager.loading.wait(5)
    assert _cancel(north, job_id) == "requested"
    time.sleep(0.2)  # a few beats: the worker learns of the cancel
    hold.set()  # the load ends; the next safe point stops the job
    thread.join(10)
    job = _job(north, job_id)
    assert (job.status, job.cancel_requested, job.claimed_by) == ("cancelled", True, None)
    assert job.finished_at is not None and manager.transcriptions == 0
    assert _kinds(north, job_id)[-1] == "cancelled"
    assert [e["type"] for e in _table(outbox_events)] == ["job.cancelled"]
    assert _table(transcripts) == []
    assert len(_keys(blobs, "files")) == 2  # the input file and its recognition audio are kept


def test_a_cancel_that_comes_while_the_result_is_stored_lets_the_job_succeed(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented race: past the transcription the job finishes; it ends ``succeeded``
    with ``cancel_requested`` set."""
    job_id = _submit(north, blobs, _request(retention="keep"))
    real = transcribe_job._document

    def slow_document(*args, **kwargs):
        assert _cancel(north, job_id) == "requested"
        time.sleep(0.2)  # beats see the cancel while the job is finishing
        return real(*args, **kwargs)

    monkeypatch.setattr(transcribe_job, "_document", slow_document)
    _worker(blobs).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.cancel_requested) == ("succeeded", True)
    assert len(_table(transcripts)) == 1


def test_a_transient_failure_of_a_job_whose_cancel_was_requested_ends_it(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    hold = threading.Event()
    manager = FakeHost(fail=RuntimeError("device lost"), hold_transcribe=hold)
    thread = _run_in_background(_worker(blobs, manager))
    assert manager.transcribing.wait(5)
    _cancel(north, job_id)
    hold.set()
    thread.join(10)
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.error) == ("cancelled", 1, None)
    assert _kinds(north, job_id)[-1] == "cancelled"
    assert [e["type"] for e in _table(outbox_events)] == ["job.cancelled"]


def test_a_shutdown_hand_back_of_a_job_whose_cancel_was_requested_ends_it(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    worker = _worker(blobs)
    job = claims.claim(worker.worker_id, worker.config)
    assert job is not None
    _cancel(north, job_id)
    assert claims.hand_back(job, worker.worker_id)
    after = _job(north, job_id)
    assert (after.status, after.handbacks, after.finished_at is not None) == ("cancelled", 1, True)
    assert _kinds(north, job_id)[-2:] == ["handed_back", "cancelled"]


def test_lease_recovery_of_a_job_whose_cancel_was_requested_ends_it(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    worker = _worker(blobs)
    assert claims.claim(worker.worker_id, worker.config) is not None
    _cancel(north, job_id)
    _expire_all_leases()
    recovery.recover_expired_leases(max_lease_losses=3)
    job = _job(north, job_id)
    assert (job.status, job.lease_losses) == ("cancelled", 1)
    assert _kinds(north, job_id)[-1] == "cancelled"
    assert [e["type"] for e in _table(outbox_events)] == ["job.cancelled"]


def test_the_heartbeat_reports_a_requested_cancel(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    worker = _worker(blobs)
    job = claims.claim(worker.worker_id, worker.config)
    assert job is not None
    beat = claims.Heartbeat(north.context, job.id, worker.worker_id, QueueConfig(lease_secs=900))
    assert beat.beat() and beat.stop_reason() is None
    _cancel(north, job_id)
    assert beat.beat() and beat.stop_reason() == claims.CANCELLED


def test_a_cancel_during_the_transcription_stores_nothing(north: Tenant, blobs: BlobStore) -> None:
    """The transcription runs to its end; the job stops before its result is stored."""
    job_id = _submit(north, blobs, _request(retention="keep"))
    hold = threading.Event()
    manager = FakeHost(hold_transcribe=hold)
    thread = _run_in_background(_worker(blobs, manager))
    assert manager.transcribing.wait(5)
    _cancel(north, job_id)
    time.sleep(0.2)  # a few beats: the worker learns of the cancel
    hold.set()
    thread.join(10)
    job = _job(north, job_id)
    assert (job.status, job.attempts) == ("cancelled", 0)
    assert _table(transcripts) == [] and _keys(blobs, "transcripts") == []
    assert _table(usage_records) == []
    assert _keys(blobs, "work") == []  # the checkpoints ended with the job


# -- the stage runner on the store -------------------------------------------------


def _stages(tenant: Tenant, job_id: uuid.UUID) -> dict[str, tuple[str, str | None]]:
    return {s["stage"]: (s["status"], s.get("reason")) for s in _job(tenant, job_id).stages or []}


def test_the_job_records_its_stages_and_the_api_shows_them(north: Tenant, blobs: BlobStore) -> None:
    from specivo_speech.api.v1.render import job_resource

    job_id = _submit(north, blobs)
    _worker(blobs).round(threading.Event())
    job = _job(north, job_id)
    assert _stages(north, job_id) == {
        "vad": ("ok", None),
        "language_id": ("skipped", "not_needed"),  # the request names the language
        "recognition": ("ok", None),
        "alignment": ("ok", None),  # the plan's aligner (whisper-small times no words)
        "diarization": ("skipped", "not_requested"),
        "punctuation": ("ok", "in_recognition"),
    }
    resource = job_resource(job)
    assert resource.plan is not None and resource.plan["stages"]["recognition"]["model"] == "whisper-small"
    assert resource.progress == 1.0 and resource.stage is None
    (recognition,) = [s for s in resource.stages if s.stage == "recognition"]
    assert (recognition.model, recognition.tries, recognition.restored) == ("whisper-small", 1, False)
    assert "key" not in recognition.model_dump()
    with begin() as conn:
        started = [e.data for e in job_events.list_for_job(conn, north.context, job_id) if e.kind == "stage_started"]
    assert started == [  # newest first
        {"stage": "alignment", "model": "wav2vec2-large-xlsr-53-th"},
        {"stage": "recognition", "model": "whisper-small"},
        {"stage": "vad", "model": "silero-vad-v6"},
    ]
    assert _keys(blobs, "work") == []  # the checkpoints ended with the job


def test_a_retried_job_restores_the_finished_recognition(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _submit(north, blobs)
    original = transcribe_job._write_transcript
    calls = {"n": 0}

    def fails_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("store unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(transcribe_job, "_write_transcript", fails_once)
    manager = FakeHost()
    worker = _worker(blobs, manager)
    worker.round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts) == ("queued", 1)
    assert len(_keys(blobs, "work")) == 3 and _stages(north, job_id)["recognition"] == ("ok", None)
    helpers.make_due(north.context, job_id)
    worker.round(threading.Event())
    assert _job(north, job_id).status == "succeeded"
    assert manager.transcriptions == 1  # the second attempt did not transcribe again
    kinds = _kinds(north, job_id)
    assert kinds[-5:] == ["claimed", "stage_restored", "stage_restored", "stage_restored", "succeeded"]
    assert "stage_finished" in kinds[: kinds.index("retry_scheduled")]
    (recognition,) = [s for s in _job(north, job_id).stages or [] if s["stage"] == "recognition"]
    assert recognition["restored"] is True
    (transcript,) = _table(transcripts)
    assert storage.decode(blobs.read_bytes(transcript["blob_key"]))["segments"][0]["text"] == "Good morning."
    assert _keys(blobs, "work") == []


def test_a_job_that_fails_for_good_leaves_no_checkpoints(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _submit(north, blobs, max_attempts=1)

    def fails(*args, **kwargs):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(transcribe_job, "_write_transcript", fails)
    _worker(blobs).round(threading.Event())
    assert _job(north, job_id).status == "failed"
    assert _keys(blobs, "work") == []


def test_a_retry_through_the_api_starts_from_the_first_stage(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs, max_attempts=1)
    _worker(blobs, FakeHost(fail=RuntimeError("device lost"))).round(threading.Event())
    job = _job(north, job_id)
    assert job.status == "failed" and job.stages
    assert (job.error["code"], job.error["stage"]) == ("transcription_failed", "recognition")
    with begin() as conn:
        retried = jobs.retry(conn, north.context, job_id)
    assert retried is not None and (retried.stages, retried.progress) == (None, None)


def test_a_stage_failure_names_its_stage_in_the_retry_event(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    _worker(blobs, FakeHost(fail=RuntimeError("device lost"))).round(threading.Event())
    with begin() as conn:
        (event,) = [e for e in job_events.list_for_job(conn, north.context, job_id) if e.kind == "retry_scheduled"]
    assert event.data is not None and event.data["stage"] == "recognition"
    assert _stages(north, job_id)["recognition"] == ("failed", "failed")  # the next attempt runs it again


# -- the runner's journal on the job row ------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _journal(tenant: Tenant, blobs: BlobStore) -> tuple[inference.StoreJournal, Clock]:
    worker = _worker(blobs)
    _submit(tenant, blobs)
    job = claims.claim(worker.worker_id, worker.config)
    assert job is not None
    clock = Clock()
    return inference.StoreJournal(job, worker.worker_id, blobs.for_tenant(tenant.context), clock=clock), clock


def test_progress_writes_are_throttled(north: Tenant, blobs: BlobStore) -> None:
    journal, clock = _journal(north, blobs)
    journal.progress(0.1)
    assert _job(north, journal.job.id).progress == 0.1
    clock.now += inference.PROGRESS_EVERY_SECS / 2
    journal.progress(0.2)
    assert _job(north, journal.job.id).progress == 0.1  # too soon
    clock.now += inference.PROGRESS_EVERY_SECS
    journal.progress(0.3)
    assert _job(north, journal.job.id).progress == 0.3


def test_a_record_write_counts_as_a_progress_write(north: Tenant, blobs: BlobStore) -> None:
    journal, clock = _journal(north, blobs)
    journal.record([], None, 0.5, None)
    clock.now += 0.1
    journal.progress(0.6)
    assert _job(north, journal.job.id).progress == 0.5


def test_a_failed_progress_write_is_only_logged(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal, _ = _journal(north, blobs)
    calls = []

    def broken(*args: object, **kw: object) -> bool:
        if calls:
            raise AssertionError("progress written twice")
        calls.append(1)
        raise OperationalError("UPDATE", {}, Exception("database down"))

    monkeypatch.setattr(inference.jobs, "set_progress", broken)
    journal.progress(0.4)  # no error
    assert calls == [1]


def test_progress_and_record_raise_lost_claim_when_the_job_is_no_longer_ours(north: Tenant, blobs: BlobStore) -> None:
    journal, clock = _journal(north, blobs)
    _expire_all_leases()
    recovery.recover_expired_leases(max_lease_losses=3)  # handed back: no longer this worker's
    with pytest.raises(LostClaim):
        journal.progress(0.5)
    assert issubclass(LostClaim, StageStopped)
    clock.now += inference.PROGRESS_EVERY_SECS
    with pytest.raises(LostClaim):
        journal.record([], None, 0.5, ("stage_started", {"stage": "recognition"}))
    assert "stage_started" not in _kinds(north, journal.job.id)


def test_a_checkpoint_the_store_cannot_read_is_none(north: Tenant, blobs: BlobStore) -> None:
    journal, _ = _journal(north, blobs)
    assert journal.load_checkpoint("recognition") is None
    journal.save_checkpoint("recognition", b"{}")
    assert journal.load_checkpoint("recognition") == b"{}"
    key = blob_keys.work(journal._tenant, journal.job.id, "recognition.json")
    blobs.delete(key)
    assert isinstance(blobs, LocalBlobStore)
    (blobs.root / key).mkdir(parents=True)  # unreadable: a directory where the blob was
    assert journal.load_checkpoint("recognition") is None
