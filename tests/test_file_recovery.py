"""Claims, heartbeats, stale-claim recovery and automatic retries of batch files.

The daemon is synchronous psycopg2 code, so these tests are synchronous too. Model work
is replaced by fakes: ``_process_single`` is patched, the ModelManager gets a fake engine.
"""

from __future__ import annotations

import socket
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import psycopg2
import psycopg2.extras
import pytest

from specivo_speech.core.errors import SourceMissing, UnsupportedInput
from specivo_speech.engines.model_manager import ModelManager
from specivo_speech.queue import claims
from specivo_speech.registry import model_registry as reg
from specivo_speech.workers import daemon as worker
from tests.test_daemon_worker import DSN, _create_file, _create_queue


def _connect():
    return psycopg2.connect(DSN, cursor_factory=psycopg2.extras.RealDictCursor)


@pytest.fixture
def conn():
    c = _connect()
    with c.cursor() as cur:
        cur.execute("TRUNCATE logs, files, queues, settings RESTART IDENTITY CASCADE")
        cur.execute("""
            INSERT INTO settings (key, value) VALUES
                ('daemon_status', 'idle'), ('models_loaded', 'false'),
                ('current_file_id', ''), ('log_retention_days', '30'),
                ('shutdown_delay_secs', '60'), ('default_language', 'auto'),
                ('default_quality', 'best'), ('default_model', 'gigaam-v4-ctc')
        """)
    c.commit()
    yield c
    c.close()


CFG = claims.RecoveryConfig(heartbeat_secs=30, stale_secs=300, max_retries=2, backoff_secs=60, backoff_max_secs=3600)


def _row(conn, file_id: str) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT *, next_attempt_at > NOW() AS waits FROM files WHERE id = %s", (file_id,))
        row = dict(cur.fetchone())
    conn.commit()
    return row


def _set(conn, file_id: str, sql_set: str, *args) -> None:
    with conn.cursor() as cur:
        cur.execute(f"UPDATE files SET {sql_set} WHERE id = %s", (*args, file_id))
    conn.commit()


def _events(conn, event: str) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM logs WHERE event = %s ORDER BY id", (event,))
        rows = [dict(r) for r in cur.fetchall()]
    conn.commit()
    return rows


def _queue_status(conn, queue_id: str) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT status::text AS s FROM queues WHERE id = %s", (queue_id,))
        s = cur.fetchone()["s"]
    conn.commit()
    return s


def _working(conn, file_id: str, claimant: str, heartbeat_age_secs: int | None, retry_count: int = 0) -> None:
    """Put a file in the state a daemon leaves behind when it dies mid-file."""
    if heartbeat_age_secs is None:
        _set(
            conn,
            file_id,
            "status = 'transcribing', claimed_by = %s, heartbeat_at = NULL, "
            "updated_at = NOW() - interval '1 hour', retry_count = %s",
            claimant,
            retry_count,
        )
    else:
        _set(
            conn,
            file_id,
            "status = 'transcribing', claimed_by = %s, "
            "heartbeat_at = NOW() - make_interval(secs => %s), retry_count = %s",
            claimant,
            heartbeat_age_secs,
            retry_count,
        )


# --- claim --------------------------------------------------------------------


class TestClaim:
    def test_claim_takes_the_file_in_one_transaction(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)

        row = claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:1:aa")

        assert str(row["id"]) == f
        r = _row(conn, f)
        assert r["status"] == "converting"
        assert r["claimed_by"] == "h:1:aa"
        assert r["heartbeat_at"] is not None and r["started_at"] is not None
        # a second daemon finds nothing
        assert claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:2:bb") is None

    def test_claim_skips_a_file_waiting_for_its_retry(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _set(conn, f, "next_attempt_at = NOW() + interval '1 minute'")
        assert claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:1:aa") is None

        _set(conn, f, "next_attempt_at = NOW() - interval '1 second'")
        row = claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:1:aa")
        assert str(row["id"]) == f
        assert _row(conn, f)["next_attempt_at"] is None

    def test_claimant_is_unique_per_process_start(self):
        a, b = claims.new_claimant(), claims.new_claimant()
        assert a != b
        assert a.split(":")[0] == socket.gethostname()


# --- stale-claim recovery -----------------------------------------------------


class TestRecovery:
    def test_stale_working_file_returns_to_pending(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _working(conn, f, "other-host:7:aa", heartbeat_age_secs=600)

        rows = claims.recover_stale(conn, CFG.stale_secs, CFG.max_retries)

        assert [str(r["id"]) for r in rows] == [f]
        r = _row(conn, f)
        assert r["status"] == "pending"
        assert r["retry_count"] == 1
        assert r["claimed_by"] is None and r["heartbeat_at"] is None
        assert r["next_attempt_at"] is not None and not r["waits"]
        assert "interrupted" in r["error_message"]
        # and the claim query picks it up again
        assert str(claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:1:aa")["id"]) == f

    def test_fresh_heartbeat_is_left_alone(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _working(conn, f, "other-host:7:aa", heartbeat_age_secs=10)

        assert claims.recover_stale(conn, CFG.stale_secs, CFG.max_retries) == []
        assert _row(conn, f)["status"] == "transcribing"

    def test_row_from_before_heartbeats_uses_updated_at(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _working(conn, f, None, heartbeat_age_secs=None)

        rows = claims.recover_stale(conn, CFG.stale_secs, CFG.max_retries)
        assert [str(r["id"]) for r in rows] == [f]

    def test_exhausted_attempts_fail_the_file_and_close_the_queue(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _working(conn, f, "other-host:7:aa", heartbeat_age_secs=600, retry_count=2)

        worker._sweep(conn, CFG)

        r = _row(conn, f)
        assert r["status"] == "failed"
        assert r["retry_count"] == 3
        assert r["next_attempt_at"] is None
        assert _queue_status(conn, q) == "completed"
        [event] = _events(conn, "file_recovered")
        assert event["level"] == "error"
        assert event["data"]["previous_claimant"] == "other-host:7:aa"

    def test_completed_and_pending_files_are_not_touched(self, conn):
        q = _create_queue(conn)
        done = _create_file(conn, q, "a.mp3", status="completed")
        waiting = _create_file(conn, q, "b.mp3", position=1)
        _set(conn, done, "updated_at = NOW() - interval '1 day'")
        _set(conn, waiting, "updated_at = NOW() - interval '1 day'")

        assert claims.recover_stale(conn, CFG.stale_secs, CFG.max_retries) == []

    def test_restart_recovers_this_hosts_dead_claims_at_once(self, conn):
        """Kill the daemon mid-file: after a restart the file is taken again at once."""
        q = _create_queue(conn)
        f = _create_file(conn, q)
        host = socket.gethostname()
        # same host, our own pid (a restarted container is pid 1 again), older token
        _working(conn, f, f"{host}:{__import__('os').getpid()}:old", heartbeat_age_secs=5)
        other_host = _create_file(conn, q, "c.mp3", position=1)
        _working(conn, other_host, "elsewhere:1:aa", heartbeat_age_secs=5)

        me = f"{host}:{__import__('os').getpid()}:new"
        worker.recover_at_start(conn, me, CFG)

        assert _row(conn, f)["status"] == "pending"
        assert _row(conn, other_host)["status"] == "transcribing"  # may still be alive
        assert str(claims.claim_next(conn, worker.NEXT_FILE_SQL, me)["id"]) == f

    def test_restart_leaves_a_live_process_on_this_host_alone(self, conn):
        import subprocess
        import sys

        q = _create_queue(conn)
        f = _create_file(conn, q)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            host = socket.gethostname()
            _working(conn, f, f"{host}:{proc.pid}:aa", heartbeat_age_secs=5)
            assert claims.recover_own_host(conn, f"{host}:{__import__('os').getpid()}:me", CFG.max_retries) == []
        finally:
            proc.kill()
            proc.wait()
        assert claims.recover_own_host(conn, f"{host}:{__import__('os').getpid()}:me", CFG.max_retries) != []


# --- heartbeat ----------------------------------------------------------------


class TestHeartbeat:
    def test_heartbeat_thread_updates_only_its_claim(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _working(conn, f, "h:1:aa", heartbeat_age_secs=1000)
        before = _row(conn, f)["heartbeat_at"]

        with claims.Heartbeat(_connect, f, "h:1:aa", interval=0.05) as hb:
            deadline = time.monotonic() + 5
            while hb.beats < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        assert hb.beats >= 2 and not hb.lost
        assert _row(conn, f)["heartbeat_at"] > before

    def test_heartbeat_notices_a_lost_claim(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _working(conn, f, "someone-else:1:aa", heartbeat_age_secs=1000)

        with claims.Heartbeat(_connect, f, "h:1:aa", interval=0.05) as hb:
            deadline = time.monotonic() + 5
            while hb.beats < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
        assert hb.lost

    def test_heartbeat_survives_database_errors(self):
        calls = []

        def broken_factory():
            calls.append(1)
            raise psycopg2.OperationalError("down")

        with claims.Heartbeat(broken_factory, str(uuid.uuid4()), "h:1:aa", interval=0.02):
            time.sleep(0.15)
        assert len(calls) >= 2  # kept trying, never raised


# --- automatic retry ----------------------------------------------------------


class TestRetry:
    def test_backoff_doubles_and_is_capped(self):
        assert [CFG.backoff_for(n) for n in range(8)] == [60, 120, 240, 480, 960, 1920, 3600, 3600]

    def test_retryable_error_goes_back_to_pending_with_backoff(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)

        out = claims.record_failure(conn, f, "MemoryError: x", True, CFG)

        assert out == {"status": "pending", "retry_count": 1, "delay_secs": 60}
        r = _row(conn, f)
        assert r["status"] == "pending" and r["waits"]
        assert claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:1:aa") is None
        assert not worker._check_queue_complete(conn, q)  # queue stays open

    def test_last_attempt_fails_for_good(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _set(conn, f, "retry_count = 2")

        out = claims.record_failure(conn, f, "MemoryError: x", True, CFG)
        assert out["status"] == "failed" and out["retry_count"] == 3

    def test_permanent_error_fails_at_once(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        out = claims.record_failure(conn, f, "SourceMissing", False, CFG)
        assert out["status"] == "failed" and out["retry_count"] == 1

    @pytest.mark.parametrize(
        "exc,retryable",
        [
            (MemoryError(), True),
            (RuntimeError("model load failed"), True),
            (SourceMissing("gone"), False),
            (UnsupportedInput("not audio"), False),
            (reg.ComboError("unknown model 'x'"), False),
        ],
    )
    def test_error_classification(self, exc, retryable):
        assert claims.is_retryable(exc) is retryable


# --- the worker loop ----------------------------------------------------------


class FakeEngine:
    def __init__(self, name):
        self.name = name
        self.unloaded = False

    def load(self, spec, device, compute_type, hf_token, diarize_device=None):
        pass

    def unload(self):
        self.unloaded = True

    def transcribe(self, filepath, language, diarize_method):
        return {"result": {"segments": []}, "detected_language": "en", "model_name": self.name, "duration_secs": 1.0}


def _manager(created: list) -> ModelManager:
    def make(name):
        created.append(FakeEngine(name))
        return created[-1]

    return ModelManager("cpu", "int8", None, engine_factory=make)


def _run_loop(
    manager, until, *, idle_unload_secs=0.0, timeout=10.0, config=CFG, process=None, tmp_path=Path("/tmp")
) -> None:
    """Run the worker loop in a thread until ``until()`` is true."""
    flag = threading.Event()
    kwargs = dict(
        conn_factory=_connect,
        manager=manager,
        device="cpu",
        compute_type="int8",
        transcripts_dir=tmp_path,
        uploads_dir=tmp_path,
        shutdown_flag=flag,
        recovery=config,
        idle_unload_secs=idle_unload_secs,
        idle_sleep=0.02,
    )
    with patch.object(worker, "_process_single", process or (lambda **kw: None)):
        t = threading.Thread(target=worker.run_worker_loop, kwargs=kwargs, daemon=True)
        t.start()
        deadline = time.monotonic() + timeout
        try:
            while not until() and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            flag.set()
            t.join(timeout=5)
    assert until(), "condition not reached"


class TestWorkerLoop:
    def test_processing_error_schedules_a_retry_and_keeps_the_queue_open(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)

        def boom(**kw):
            raise MemoryError("out of memory")

        _run_loop(
            _manager([]),
            lambda: _row(conn, f)["status"] == "pending" and _row(conn, f)["retry_count"] == 1,
            process=boom,
        )

        assert _row(conn, f)["waits"]
        assert _queue_status(conn, q) == "active"
        assert _events(conn, "file_retry_scheduled")

    def test_permanent_error_fails_and_completes_the_queue(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)

        def missing(**kw):
            raise SourceMissing("source file is missing")

        _run_loop(_manager([]), lambda: _queue_status(conn, q) == "completed", process=missing)
        r = _row(conn, f)
        assert r["status"] == "failed" and r["retry_count"] == 1

    def test_missing_upload_is_a_permanent_error(self, conn, tmp_path):
        q = _create_queue(conn)
        f = _create_file(conn, q)  # stored_path points at a file that does not exist
        created: list = []
        flag = threading.Event()
        kwargs = dict(
            conn_factory=_connect,
            manager=_manager(created),
            device="cpu",
            compute_type="int8",
            transcripts_dir=tmp_path,
            uploads_dir=tmp_path,
            shutdown_flag=flag,
            recovery=CFG,
            idle_sleep=0.02,
        )
        t = threading.Thread(target=worker.run_worker_loop, kwargs=kwargs, daemon=True)
        t.start()
        deadline = time.monotonic() + 10
        while _row(conn, f)["status"] != "failed" and time.monotonic() < deadline:
            time.sleep(0.02)
        flag.set()
        t.join(timeout=5)
        r = _row(conn, f)
        assert r["status"] == "failed" and "SourceMissing" in r["error_message"]

    def test_interrupted_file_is_finished_after_restart(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        host = socket.gethostname()
        _working(conn, f, f"{host}:999999:dead", heartbeat_age_secs=1)

        def finish(conn, file_row, **kw):
            worker._set_file_status(conn, str(file_row["id"]), "completed", completed_at="NOW()")

        _run_loop(_manager([]), lambda: _row(conn, f)["status"] == "completed", process=lambda **kw: finish(**kw))
        assert _queue_status(conn, q) == "completed"
        assert _events(conn, "file_recovered")[0]["data"]["reason"] == "restart"
        # the interrupted attempt is history in the logs, not the finished file's state
        r = _row(conn, f)
        assert r["error_message"] is None and r["next_attempt_at"] is None
        assert r["claimed_by"] is None and r["heartbeat_at"] is None
        assert r["retry_count"] == 1

    def test_completion_clears_error_of_an_earlier_attempt(self, conn):
        q = _create_queue(conn)
        f = _create_file(conn, q)
        _working(conn, f, "h:1:aa", heartbeat_age_secs=1, retry_count=1)
        _set(conn, f, "error_message = 'interrupted: x', next_attempt_at = NOW()")

        worker._set_file_status(conn, f, "completed", completed_at="NOW()")

        r = _row(conn, f)
        assert r["status"] == "completed" and r["error_message"] is None
        assert r["next_attempt_at"] is None and r["claimed_by"] is None
        assert r["heartbeat_at"] is None and r["retry_count"] == 1


# --- model loaded lazily, unloaded when idle -----------------------------------


class TestIdleUnload:
    def test_model_is_released_after_idle_time_and_reloaded_for_the_next_file(self, conn):
        created: list = []
        manager = _manager(created)
        manager.ensure("gigaam-v4-ctc")
        worker._update_setting(conn, "models_loaded", "true")

        _run_loop(manager, lambda: manager.current_id() is None, idle_unload_secs=0.1)

        assert created[0].unloaded
        assert worker._get_setting(conn, "models_loaded") == "false"
        assert _events(conn, "model_unloaded")[0]["data"]["model"] == "gigaam-v4-ctc"

        # the next file loads it again
        q = _create_queue(conn)
        f = _create_file(conn, q)

        def use_model(conn, file_row, manager, **kw):
            manager.ensure("gigaam-v4-ctc")
            worker._set_file_status(conn, str(file_row["id"]), "completed")

        _run_loop(manager, lambda: _row(conn, f)["status"] == "completed", process=lambda **kw: use_model(**kw))
        assert len(created) == 2 and manager.current_id() == "gigaam-v4-ctc"
        assert worker._get_setting(conn, "models_loaded") == "true"

    def test_zero_keeps_the_model(self, conn):
        created: list = []
        manager = _manager(created)
        manager.ensure("gigaam-v4-ctc")
        start = time.monotonic()
        _run_loop(manager, lambda: time.monotonic() - start > 0.3, idle_unload_secs=0)
        assert manager.current_id() == "gigaam-v4-ctc" and not created[0].unloaded


# --- a queue that completed and then got more files ------------------------------


def _complete_queue(conn, queue_id: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE files SET status = 'completed' WHERE queue_id = %s", (queue_id,))
        cur.execute("UPDATE queues SET status = 'completed', completed_at = NOW() WHERE id = %s", (queue_id,))
    conn.commit()


def _finish(conn, file_row, **kw):
    worker._set_file_status(conn, str(file_row["id"]), "completed", completed_at="NOW()")


class TestReusedQueue:
    def test_file_added_to_a_completed_queue_is_processed(self, conn):
        """A file that reached a completed queue without the API reopening it (for
        example inserted while the daemon was closing the queue) is still processed."""
        q = _create_queue(conn)
        _create_file(conn, q, "first.mp3", position=0)
        _complete_queue(conn, q)
        f = _create_file(conn, q, "second.mp3", position=1)

        _run_loop(
            _manager([]),
            lambda: _row(conn, f)["status"] == "completed" and _queue_status(conn, q) == "completed",
            process=lambda **kw: _finish(**kw),
        )

        assert _events(conn, "queue_reopened")[0]["data"]["source"] == "daemon"
        assert len(_events(conn, "queue_complete")) == 1

    def test_claim_reopens_the_completed_queue(self, conn):
        q = _create_queue(conn)
        _complete_queue(conn, q)
        f = _create_file(conn, q)

        row = claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:1:aa")

        assert str(row["id"]) == f and row["queue_reopened"] is True
        with conn.cursor() as cur:
            cur.execute("SELECT status::text AS s, completed_at FROM queues WHERE id = %s", (q,))
            r = cur.fetchone()
        conn.commit()
        assert r["s"] == "active" and r["completed_at"] is None

    def test_paused_queue_is_still_skipped(self, conn):
        q = _create_queue(conn)
        _create_file(conn, q)
        with conn.cursor() as cur:
            cur.execute("UPDATE queues SET status = 'paused' WHERE id = %s", (q,))
        conn.commit()
        assert claims.claim_next(conn, worker.NEXT_FILE_SQL, "h:1:aa") is None

    def test_queue_is_not_completed_while_a_new_file_waits(self, conn):
        """The completion check and update are one statement: a file added after the
        caller's own check keeps the queue open."""
        q = _create_queue(conn)
        _create_file(conn, q, "first.mp3", status="completed")
        _create_file(conn, q, "late.mp3", position=1)

        assert worker._mark_queue_completed(conn, q, "none") is False
        assert _queue_status(conn, q) == "active"
