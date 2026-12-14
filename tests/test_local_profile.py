"""``specivo-speech local``: the data directory, the key files and their permissions, and the
whole service as one process (``tests.fake_local``: only the models are fake).

Needs ffmpeg and no database server, and runs whatever ``SPEECH_TEST_DB`` is.
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import wave
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from specivo_speech.cli import local as command
from specivo_speech.core import keys as keygen
from specivo_speech.core.settings import RealtimeSettings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.local import credentials
from specivo_speech.local.app import build_app
from specivo_speech.local.datadir import DataDir, DataDirError
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import keys, tenants
from tests.databases import sqlite_store

ROOT = Path(__file__).resolve().parents[1]
# Settings of the test run that the process must not see.
_OURS = re.compile(r"DATABASE_|MIGRATION_|PG|SPEECH_|BLOB_|MIGRATE_|WARM_|REALTIME_|MODELS_|SCRATCH_|ENVIRONMENT")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _wav(seconds: float = 2.0) -> bytes:
    """A tone, so it is not silence."""
    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(16000)
        samples = (int(12000 * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(int(seconds * 16000)))
        file.writeframes(b"".join(struct.pack("<h", s) for s in samples))
    return out.getvalue()


# -- the data directory ---------------------------------------------------------------------


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    found = DataDir.at(tmp_path / "data")
    found.create()
    return found


def test_the_directory_is_its_owners_alone(data: DataDir) -> None:
    assert _mode(data.path) == 0o700
    assert {p.name: _mode(p) for p in data.path.iterdir()} == {"blobs": 0o700, "scratch": 0o700, "models": 0o700}


def test_a_directory_that_holds_only_models_is_closed(tmp_path: Path) -> None:
    (tmp_path / "data" / "models").mkdir(parents=True)
    (tmp_path / "data").chmod(0o755)
    DataDir.at(tmp_path / "data").create()
    assert _mode(tmp_path / "data") == 0o700


@pytest.mark.parametrize("holds", ["speech.db", "notes.txt"])
def test_a_directory_in_use_and_open_to_others_is_refused(tmp_path: Path, holds: str) -> None:
    """Also one that holds something else: it is not ours to close."""
    found = DataDir.at(tmp_path / "data")
    (found.path / "models").mkdir(parents=True)
    (found.path / holds).touch()
    found.path.chmod(0o750)
    with pytest.raises(DataDirError, match=r"mode 0750.*chmod 700"):
        found.create()
    assert _mode(found.path) == 0o750


@pytest.mark.parametrize("name", ["speech.db", "speech.db-wal", "speech.db-shm", ".env", "blobs", "scratch"])
def test_what_is_in_the_directory_is_its_owners_alone(data: DataDir, tmp_path: Path, name: str) -> None:
    file = data.path / name
    if file.is_dir():
        file.chmod(0o755)
    else:
        file.touch(mode=0o644)
        file.chmod(0o644)
    with pytest.raises(DataDirError, match=r"chmod (600|700)"):
        data.create()
    if file.is_dir():
        file.rmdir()
    else:
        file.unlink()
    file.symlink_to(tmp_path / "elsewhere")  # also one that leads nowhere
    with pytest.raises(DataDirError, match="symbolic link"):
        data.create()
    assert not (tmp_path / "elsewhere").exists()


def test_a_directory_that_cannot_be_written_is_refused(data: DataDir) -> None:
    data.path.chmod(0o500)
    try:
        with pytest.raises(DataDirError, match=r"Permission denied"), data.locked():
            pass
        with pytest.raises(DataDirError, match=r"cannot write .*secret-key: Permission denied"):
            credentials.secret_key(data)
    finally:
        data.path.chmod(0o700)


def test_a_second_process_is_refused(data: DataDir) -> None:
    with data.locked(), pytest.raises(DataDirError, match="another `specivo-speech local`"), data.locked():
        pass
    with data.locked():  # free again
        pass


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.1", "localhost"])
def test_only_the_loopback_address_is_served(host: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        command.main(["--host", host])
    assert exit_.value.code == 2
    assert "this computer only" in capsys.readouterr().err


def test_an_unknown_word_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        command.main(["serve"])
    assert exit_.value.code == 2 and "unrecognized arguments: serve" in capsys.readouterr().err


# -- the key files --------------------------------------------------------------------------


def _usable() -> list[str]:
    with begin() as conn:
        tenant = tenants.get_by_name(conn, "local")
        assert tenant is not None
        rows = keys.list_for_tenant(conn, TenantContext(tenant.id))
        return [row.prefix for row in rows if row.revoked_at is None]


@pytest.fixture
def stored(data: DataDir) -> Iterator[DataDir]:
    with sqlite_store(data.path):
        yield data


def test_the_key_is_made_once_and_has_every_scope(stored: DataDir) -> None:
    credentials.ensure_api_key(stored)
    key = stored.api_key.read_text()
    assert _mode(stored.api_key) == 0o600 and key.endswith("\n")
    credentials.ensure_api_key(stored)
    assert stored.api_key.read_text() == key
    assert _usable() == [keygen.key_prefix(key)]
    with begin() as conn:
        found = keys.find_by_hash(conn, keygen.hash_key(key.strip()))
    assert found is not None and found.local_only
    assert set(found.scopes) == {*keygen.SCOPES, keygen.OPERATOR}


def test_a_key_the_database_lost_is_stored_again(data: DataDir, tmp_path: Path) -> None:
    with sqlite_store(data.path):
        credentials.ensure_api_key(data)
    key = data.api_key.read_text().strip()
    (tmp_path / "fresh").mkdir()
    with sqlite_store(tmp_path / "fresh"):
        credentials.ensure_api_key(data)
        assert data.api_key.read_text().strip() == key
        assert _usable() == [keygen.key_prefix(key)]


def test_a_rotation_replaces_the_key(stored: DataDir) -> None:
    credentials.ensure_api_key(stored)
    old = stored.api_key.read_text().strip()
    credentials.rotate_api_key(stored)
    new = stored.api_key.read_text().strip()
    assert new != old and _mode(stored.api_key) == 0o600
    assert _usable() == [keygen.key_prefix(new)]
    assert not (stored.path / "api-key.new").exists()

    stored.api_key.write_text(old + "\n")  # the old file put back
    with pytest.raises(DataDirError, match=r"was revoked.*--rotate-key"):
        credentials.ensure_api_key(stored)
    assert _usable() == [keygen.key_prefix(new)]


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620])
def test_a_key_file_open_to_others_is_refused(stored: DataDir, mode: int) -> None:
    credentials.ensure_api_key(stored)
    stored.api_key.chmod(mode)
    with pytest.raises(DataDirError, match="chmod 600"):
        credentials.ensure_api_key(stored)


def test_a_key_file_that_is_a_link_or_holds_no_key_is_refused(stored: DataDir, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.touch(mode=0o600)
    stored.api_key.symlink_to(elsewhere)
    with pytest.raises(DataDirError, match="symbolic link"):
        credentials.ensure_api_key(stored)
    stored.api_key.unlink()
    stored.api_key.touch(mode=0o600)
    with pytest.raises(DataDirError, match="holds no API key"):
        credentials.ensure_api_key(stored)


def test_the_secret_key_is_made_once(data: DataDir) -> None:
    value = credentials.secret_key(data)
    assert len(value) >= 32 and _mode(data.secret_key) == 0o600
    assert credentials.secret_key(data) == value
    data.secret_key.write_text("short\n")
    with pytest.raises(DataDirError, match="holds no key"):
        credentials.secret_key(data)


# -- doctor ---------------------------------------------------------------------------------


def _doctor(data: Path, *args: str) -> tuple[int, dict[str, str]]:
    """In a process of its own: it turns the settings of the process into the profile's."""
    kept = {name: value for name, value in os.environ.items() if not _OURS.match(name)}
    done = subprocess.run(
        [sys.executable, "-m", "specivo_speech.cli.main", "doctor", "--process", "local", "--json", *args]
        + ["--data-dir", str(data)],
        cwd=data.parent,
        env=kept,
        capture_output=True,
        text=True,
        check=False,
    )
    rows = [json.loads(line) for line in done.stdout.splitlines()]
    return done.returncode, {row["check"]: row["status"] for row in rows}


def test_doctor_checks_the_directory(stored: DataDir) -> None:
    credentials.ensure_api_key(stored)
    credentials.secret_key(stored)
    for file in stored.files:
        if file.is_file():
            file.chmod(0o600)  # the profile's umask
    _, found = _doctor(stored.path)
    files = ("data_dir", "api_key_file", "secret_key_file", "database_file", "data_files")
    sqlite = ("schema", "sqlite_version", "sqlite_journal", "sqlite_foreign_keys", "sqlite_integrity")
    assert {name: found.get(name) for name in (*files, *sqlite)} == dict.fromkeys((*files, *sqlite), "pass")
    assert not {"db_url", "environment", "network_reach"} & set(found)  # a server's
    assert found["sandbox_mode"] == ("pass" if sys.platform.startswith("linux") else "warn")

    stored.api_key.chmod(0o644)
    code, found = _doctor(stored.path, "--no-database")
    assert (code, found["api_key_file"], "schema" in found) == (1, "fail", False)


def test_doctor_refuses_a_setting_that_stops_the_start(stored: DataDir) -> None:
    env_file = stored.path / ".env"
    env_file.touch(mode=0o600)
    for line in ("WEBHOOK_TIMEOUT_SECS=0", "IDEMPOTENCY_TTL_SECS=1"):  # the housekeeper's, the API's
        env_file.write_text(line + "\n")
        assert _doctor(stored.path)[0] == 2, line


def test_doctor_before_the_first_start(tmp_path: Path) -> None:
    assert _doctor(tmp_path / "nowhere")[0] == 2
    assert not (tmp_path / "nowhere").exists()


# -- the process ----------------------------------------------------------------------------


class Local:
    """Processes of the profile on one data directory."""

    def __init__(self, tmp_path: Path) -> None:
        self.data = tmp_path / "my data"  # a space: the path goes through a URL
        self.cwd = tmp_path  # no .env there
        self.log = tmp_path / "local.log"
        self.procs: list[subprocess.Popen[bytes]] = []
        self.url = ""

    def popen(self, *args: str, **env: str) -> subprocess.Popen[bytes]:
        kept = {name: value for name, value in os.environ.items() if not _OURS.match(name)}
        with self.log.open("ab") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "tests.fake_local", "--data-dir", str(self.data), *args],
                cwd=self.cwd,
                env={**kept, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1", **env},
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        self.procs.append(proc)
        return proc

    def start(self, **env: str) -> subprocess.Popen[bytes]:
        before = self.output().count("http://127.0.0.1:")
        # polling every minute: what a test sees sooner came by a wake-up
        proc = self.popen("--port", "0", QUEUE_POLL_SECS="60", **env)

        def ready() -> bool:
            assert proc.poll() is None, self.output()
            addresses = re.findall(r"http://127\.0\.0\.1:(\d+)\nAPI key", self.output())
            if len(addresses) == 0 or self.output().count("http://127.0.0.1:") == before:
                return False
            self.url = f"http://127.0.0.1:{addresses[-1]}"
            try:
                return httpx.get(f"{self.url}/readyz").status_code == 200
            except httpx.TransportError:
                return False

        self.wait_for(ready, "the server")
        return proc

    def output(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    def wait_for(self, check: Callable[[], bool], what: str, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for {what}\n{self.output()}")

    def key(self) -> str:
        return (self.data / "api-key").read_text().strip()

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.key()}", **kwargs.pop("headers", {})}
        return httpx.request(method, self.url + path, headers=headers, timeout=20, **kwargs)

    def submit(self) -> str:
        request = '{"language": "en", "word_timings": "off", "diarization": {"mode": "off"}}'
        files = {"file": ("tone.wav", _wav(), "audio/wav"), "options": (None, request, "application/json")}
        answer = self.call("POST", "/v1/transcriptions", files=files)
        assert answer.status_code == 202, answer.text + self.output()
        return answer.json()["id"]

    def status(self, job_id: str) -> str:
        return self.call("GET", f"/v1/jobs/{job_id}").json()["status"]

    def stop(self, proc: subprocess.Popen[bytes]) -> None:
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(20) == 0, self.output()


@pytest.fixture
def local(tmp_path: Path) -> Iterator[Local]:
    found = Local(tmp_path)
    yield found
    for proc in found.procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)


def test_one_process_serves_batch_and_recognize(local: Local) -> None:
    proc = local.start()
    assert _mode(local.data) == 0o700
    assert {name: _mode(local.data / name) for name in ("api-key", "secret-key", "speech.db", "lock")} == dict.fromkeys(
        ("api-key", "secret-key", "speech.db", "lock"), 0o600
    )

    submitted = time.monotonic()
    job_id = local.submit()
    local.wait_for(lambda: local.status(job_id) == "succeeded", "the transcription", 15)
    assert time.monotonic() - submitted < 15  # not after the poll interval
    assert local.call("GET", f"/v1/jobs/{job_id}/transcript").status_code == 200

    wav = {"Content-Type": "audio/wav"}
    recognized = local.call("POST", "/v1/recognize", content=_wav(), headers=wav)
    assert (recognized.status_code, recognized.json()["text"]) == (200, "Good afternoon."), local.output()
    assert local.call("GET", "/v1/recognize/status").json()["ready"] is True

    assert local.call("GET", "/v1/admin/status").status_code == 200  # the operator's scope
    refused = local.call(
        "POST", "/v1/webhook-endpoints", json={"url": "https://example.com/hook", "events": ["job.succeeded"]}
    )
    assert (refused.status_code, refused.json()["error"]["code"]) == (503, "webhooks_unavailable")
    # through a proxy the key does not work: it is for this computer
    assert local.call("GET", "/v1/models", headers={"X-Forwarded-For": "192.0.2.1"}).status_code in (401, 403)

    second = local.popen("--port", "0")
    assert second.wait(20) == 2
    assert "another `specivo-speech local`" in local.output()

    key = local.key()
    assert key not in local.output()
    local.stop(proc)
    local.start()
    assert local.key() == key and local.status(job_id) == "succeeded"


def test_a_stop_hands_the_job_back_and_the_next_start_runs_it(local: Local) -> None:
    proc = local.start(FAKE_TRANSCRIBE_SECS="60", WORKER_SHUTDOWN_GRACE_SECS="1", WORKER_FINISH_GRACE_SECS="1")
    job_id = local.submit()
    local.wait_for(lambda: local.status(job_id) == "running", "the transcription to run")
    local.stop(proc)
    local.start()
    local.wait_for(lambda: local.status(job_id) == "succeeded", "the transcription", 15)


def test_the_next_start_takes_over_the_jobs_of_a_killed_process(local: Local) -> None:
    proc = local.start(FAKE_TRANSCRIBE_SECS="60")
    job_id = local.submit()
    local.wait_for(lambda: local.status(job_id) == "running", "the transcription to run")
    proc.kill()
    proc.wait(10)
    local.start()  # its lease had minutes left
    local.wait_for(lambda: local.status(job_id) == "succeeded", "the transcription", 15)
    with sqlite3.connect(local.data / "speech.db") as db:
        assert db.execute("SELECT lease_losses FROM jobs WHERE pool = 'inference'").fetchall() == [(1,)]


def test_the_key_is_rotated_by_a_command(local: Local) -> None:
    local.stop(local.start())
    old = local.key()
    for args in (("key", keygen.key_prefix(old), "on"), ("tenant", "local", "--vendors", "example-cloud")):
        assert local.popen("remote", *args).wait(20) == 0, local.output()
    assert local.popen("--rotate-key").wait(20) == 0
    local.start()
    assert local.key() != old
    assert local.call("GET", "/v1/models").status_code == 200
    assert local.call("GET", "/v1/models", headers={"Authorization": f"Bearer {old}"}).status_code == 401
    with sqlite3.connect(local.data / "speech.db") as db:  # the new key may do what the old one could
        assert db.execute("SELECT remote_allowed FROM api_keys WHERE revoked_at IS NULL").fetchall() == [(1,)]


@pytest.mark.parametrize("step", ["schema", "workers"])
def test_a_signal_during_the_start_ends_the_process(local: Local, step: str) -> None:
    proc = local.popen("--port", "0", FAKE_SIGTERM_IN=step)
    assert proc.wait(20) == 0, local.output()
    assert "Traceback" not in local.output()
    assert "API key: in" not in local.output()  # nothing answers there


def _refused(local: Local, **env: str) -> str:
    """What a start that exits with 2 says: one line, after the log."""
    before = len(local.output())
    assert local.popen("--port", "0", **env).wait(20) == 2, local.output()
    said = local.output()[before:]
    assert "Traceback" not in said and said.count("specivo-speech: ") == 1
    return said[said.index("specivo-speech: ") :].strip()


def test_a_database_that_cannot_be_used_ends_the_start_with_one_line(local: Local) -> None:
    local.stop(local.start())
    assert "is too old: the local profile needs" in _refused(local, FAKE_OLD_SQLITE="1")
    with sqlite3.connect(local.data / "speech.db") as db:
        db.execute("UPDATE alembic_version SET version_num = '9999_from_the_future'")
    said = _refused(local)
    assert "9999_from_the_future" in said and "a newer version made it" in said and "\n" not in said
    for name in ("speech.db", "speech.db-wal", "speech.db-shm"):
        (local.data / name).unlink(missing_ok=True)
    (local.data / "speech.db").touch(mode=0o600)
    (local.data / "speech.db").write_bytes(b"not a database " * 100)
    said = _refused(local)
    assert "file is not a database" in said and "\n" not in said


@pytest.mark.parametrize(
    ("host", "status"),
    [
        ("127.0.0.1:8000", 200),
        ("localhost", 200),
        ("LOCALHOST:9", 200),
        ("rebound.example.com", 400),
        ("127.0.0.1.example.com:8000", 400),
        ("localhost:x", 400),
        ("", 400),
    ],
)
async def test_only_this_computers_own_name_is_answered(host: str, status: int) -> None:
    app = build_app(None, RealtimeSettings())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        answer = await client.get("/healthz", headers={"Host": host})
    assert answer.status_code == status, answer.text
    if status == 400:
        assert answer.json()["error"]["code"] == "bad_request" and answer.headers["X-Request-Id"]


def test_the_env_file_is_the_data_directorys(local: Local) -> None:
    """One in the directory the service is started in belongs to something else."""
    (local.cwd / ".env").write_text("REALTIME_MODELS=no-such-model\nWORKER_DB_POOL_SIZE=many\n")
    local.stop(local.start())
    (local.data / ".env").touch(mode=0o600)
    (local.data / ".env").write_text("REALTIME_MODELS=no-such-model\n")
    assert "no-such-model" in _refused(local)


def test_a_bad_setting_of_the_housekeeper_ends_the_start(local: Local) -> None:
    """Its thread runs in this process: refused before anything is served."""
    assert "WEBHOOK_TIMEOUT_SECS" in _refused(local, WEBHOOK_TIMEOUT_SECS="0")


def test_running_without_a_sandbox_is_said(local: Local) -> None:
    local.start(MEDIA_SANDBOX="off")
    assert "Media tools run without a sandbox" in local.output()


def test_a_port_in_use_ends_the_start(local: Local) -> None:
    local.start()
    port = local.url.rsplit(":", 1)[1]
    local.data = local.cwd / "other"
    assert local.popen("--port", port).wait(20) == 2
    assert "choose another --port" in local.output()
    assert not local.data.exists()
