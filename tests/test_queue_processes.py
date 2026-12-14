"""The queue with real daemon processes: kill one mid-job, stop one mid-job, restart.

Each daemon is ``tests.fake_daemon`` (the real daemon with a model manager that only
waits) on the test database, with short leases so recovery takes seconds.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO

import pytest

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.local import LocalBlobStore
from specivo_speech.core.ids import new_id
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, job_events, jobs
from specivo_speech.store.rows import JobRow
from tests import helpers
from tests.conftest import Tenant, database_env

# Also run through PgBouncer (make test-pgbouncer).
pytestmark = pytest.mark.pgbouncer

ROOT = Path(__file__).resolve().parents[1]


class Daemons:
    """Start and stop daemon processes; every one still running is killed at the end."""

    def __init__(self, data: Path) -> None:
        self.data = data
        self.procs: list[subprocess.Popen] = []
        self._logs: list[IO[str]] = []

    def env(self, **overrides: str) -> dict[str, str]:
        env = {
            **os.environ,
            "ENVIRONMENT": "development",
            **database_env(),
            "MIGRATE_ON_START": "false",
            "DEVICE": "cpu",
            "BLOB_LOCAL_DIR": str(self.data / "blobs"),
            "JOB_LEASE_SECS": "4",
            "JOB_HEARTBEAT_SECS": "1",
            "JOB_SWEEP_SECS": "0.5",
            "QUEUE_POLL_SECS": "1",
            "WORKER_SHUTDOWN_GRACE_SECS": "1",
            "FAKE_TRANSCRIBE_SECS": "0.2",
        }
        env.update(overrides)
        return env

    def start(self, **overrides: str) -> subprocess.Popen:
        log = (self.data / f"daemon-{len(self.procs)}.log").open("w")
        self._logs.append(log)
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.fake_daemon"],
            cwd=ROOT,
            env=self.env(**overrides),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.procs.append(proc)
        return proc

    def logs(self) -> str:
        return "\n".join(p.read_text() for p in sorted(self.data.glob("daemon-*.log")))

    def stop_all(self) -> None:
        running = [proc for proc in self.procs if proc.poll() is None]
        for proc in running:
            proc.kill()
        for proc in running:
            proc.wait(10)
        for log in self._logs:
            log.close()


@pytest.fixture
def daemons(tmp_path: Path) -> Iterator[Daemons]:
    d = Daemons(tmp_path)
    yield d
    d.stop_all()


def _submit(tenant: Tenant, data: Path) -> uuid.UUID:
    file_id = new_id()
    key = blob_keys.file_content(tenant.context, file_id)
    store = LocalBlobStore(data / "blobs")
    store.put_bytes(key, b"spoken words")
    request = {
        "transcription": {
            "language": "en",
            "models": {"recognition": "whisper-small"},
            "word_timings": "off",  # recognition is the last stage that runs
            "diarization": {"mode": "off"},
            "retention": {"source": "keep"},
        }
    }
    with begin() as conn:
        files.create(conn, tenant.context, files.NewFile(id=file_id, blob_key=key, size=12, sha256="0" * 64))
    helpers.add_recognition_copy(store, tenant.context, file_id)
    with begin() as conn:
        return jobs.create(
            conn,
            tenant.context,
            jobs.NewJob(
                id=new_id(),
                request=request,
                plan=helpers.plan_of(request),
                input_file_id=file_id,
                pool="inference",
                trace_parent=None,
            ),
        ).id


def _job(tenant: Tenant, job_id: uuid.UUID) -> JobRow:
    with begin() as conn:
        job = jobs.get(conn, tenant.context, job_id)
    assert job is not None
    return job


def _kinds(tenant: Tenant, job_id: uuid.UUID) -> list[str]:
    with begin() as conn:
        return [e.kind for e in reversed(job_events.list_for_job(conn, tenant.context, job_id))]


def _wait_for(check: Callable[[], bool], timeout: float, daemons: Daemons, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}\n{daemons.logs()}")


def _transcribing(tenant: Tenant, job_id: uuid.UUID) -> Callable[[], bool]:
    return lambda: _job(tenant, job_id).stage == "recognition"


def test_a_killed_worker_does_not_fail_the_job(north: Tenant, daemons: Daemons) -> None:
    """SIGKILL mid-job, restart: the job runs again, succeeds, and spent no attempt."""
    job_id = _submit(north, daemons.data)
    first = daemons.start(FAKE_TRANSCRIBE_SECS="30")
    _wait_for(_transcribing(north, job_id), 30, daemons, "the first daemon to transcribe")
    first.kill()
    first.wait(10)
    assert _job(north, job_id).status == "running"  # nobody knows yet
    daemons.start()
    _wait_for(lambda: _job(north, job_id).status == "succeeded", 30, daemons, "the job to succeed")
    job = _job(north, job_id)
    assert (job.attempts, job.lease_losses, job.handbacks, job.error) == (0, 1, 0, None)
    assert _kinds(north, job_id) == [
        "claimed",
        "stage_started",  # vad
        "stage_finished",
        "stage_started",  # recognition
        "lease_lost",
        "claimed",
        "stage_restored",  # vad, from its checkpoint
        "stage_started",
        "stage_finished",
        "succeeded",
    ]


def test_sigterm_hands_the_job_back_without_spending_an_attempt(north: Tenant, daemons: Daemons) -> None:
    """SIGTERM mid-job with a transcription longer than the grace period: hand-back, exit 0."""
    job_id = _submit(north, daemons.data)
    first = daemons.start(FAKE_TRANSCRIBE_SECS="30")
    _wait_for(_transcribing(north, job_id), 30, daemons, "the daemon to transcribe")
    stopped_at = time.monotonic()
    first.send_signal(signal.SIGTERM)
    assert first.wait(15) == 0, daemons.logs()
    assert time.monotonic() - stopped_at < 10
    job = _job(north, job_id)
    assert (job.status, job.claimed_by, job.attempts, job.handbacks, job.lease_losses) == ("queued", None, 0, 1, 0)
    assert _kinds(north, job_id)[-1] == "handed_back"


def test_a_deploy_spends_no_attempt(north: Tenant, south: Tenant, daemons: Daemons) -> None:
    """SIGTERM to both daemons mid-job, start new ones: every job succeeds on its first attempt."""
    ids = {_submit(north, daemons.data): north, _submit(south, daemons.data): south}
    old = [daemons.start(FAKE_TRANSCRIBE_SECS="30") for _ in range(2)]
    _wait_for(lambda: all(_job(t, i).stage == "recognition" for i, t in ids.items()), 30, daemons, "both jobs")
    for proc in old:
        proc.send_signal(signal.SIGTERM)
    for proc in old:
        assert proc.wait(15) == 0
    assert all(_job(t, i).status == "queued" for i, t in ids.items())
    for _ in range(2):
        daemons.start()
    _wait_for(lambda: all(_job(t, i).status == "succeeded" for i, t in ids.items()), 30, daemons, "the jobs")
    for job_id, tenant in ids.items():
        job = _job(tenant, job_id)
        assert (job.attempts, job.handbacks, job.lease_losses) == (0, 1, 0)


def test_sigterm_lets_a_short_job_finish(north: Tenant, daemons: Daemons) -> None:
    job_id = _submit(north, daemons.data)
    proc = daemons.start(FAKE_TRANSCRIBE_SECS="1.5", WORKER_SHUTDOWN_GRACE_SECS="20")
    _wait_for(_transcribing(north, job_id), 30, daemons, "the daemon to transcribe")
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(15) == 0
    job = _job(north, job_id)
    assert (job.status, job.handbacks, job.attempts) == ("succeeded", 0, 0)


@pytest.mark.listen
def test_an_idle_daemon_wakes_on_notify_and_stops_at_once(north: Tenant, daemons: Daemons) -> None:
    """Polling every 60 s: only the notification can make the pick-up fast."""
    proc = daemons.start(QUEUE_POLL_SECS="60")
    _wait_for(lambda: "Listening for new jobs" in daemons.logs(), 30, daemons, "the daemon to listen")
    time.sleep(0.5)
    job_id = _submit(north, daemons.data)
    submitted = time.monotonic()
    _wait_for(lambda: _job(north, job_id).status != "queued", 10, daemons, "the claim")
    assert time.monotonic() - submitted < 3
    _wait_for(lambda: _job(north, job_id).status == "succeeded", 10, daemons, "the job")
    stopped_at = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(15) == 0
    assert time.monotonic() - stopped_at < 5


def test_a_second_sigterm_hands_back_without_waiting(north: Tenant, daemons: Daemons) -> None:
    job_id = _submit(north, daemons.data)
    proc = daemons.start(FAKE_TRANSCRIBE_SECS="60", WORKER_SHUTDOWN_GRACE_SECS="30")
    _wait_for(_transcribing(north, job_id), 30, daemons, "the daemon to transcribe")
    stopped_at = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(15) == 0
    assert time.monotonic() - stopped_at < 8
    job = _job(north, job_id)
    assert (job.status, job.handbacks, job.attempts) == ("queued", 1, 0)


async def test_a_video_goes_through_a_media_daemon_and_an_inference_daemon(
    client, north: Tenant, daemons: Daemons
) -> None:
    """Upload a small video through the API; a media daemon (real ffmpeg) prepares it,
    an inference daemon (fake model) transcribes it."""
    from tests import media_samples
    from tests.conftest import auth_headers
    from tests.v1 import transcribe, upload

    video = media_samples.video(daemons.data / "clip.mp4").read_bytes()
    file = await upload(client, video, part_name="clip.mp4")
    resp = await transcribe(client, file["id"], language="en", retention={"source": "keep"})
    job_id = uuid.UUID(resp.json()["id"])
    daemons.start(WORKER_POOLS="media")
    daemons.start(WORKER_POOLS="inference")
    _wait_for(lambda: _job(north, job_id).status == "succeeded", 60, daemons, "the job to succeed")
    kinds = _kinds(north, job_id)
    assert kinds.index("prepared") < kinds.index("handed_over") < kinds.index("stage_started")
    assert kinds.count("claimed") == 2 and kinds[-1] == "succeeded"
    job = await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())
    assert job.json()["status"] == "succeeded"
    with begin() as conn:
        copy = files.recognition_copy(conn, north.context, uuid.UUID(file["id"]))
    assert copy is not None and copy.media is not None and copy.media["audio_streams"][0]["sample_rate"] == 16000
    media_log = (daemons.data / "daemon-0.log").read_text()
    inference_log = (daemons.data / "daemon-1.log").read_text()
    # the media daemon has no model pool; the inference daemon registers what it can load
    model_load = re.compile(r"Models this worker can load: ")
    assert "prepared" in media_log and model_load.search(media_log) is None
    assert model_load.search(inference_log) is not None
