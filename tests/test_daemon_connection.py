"""The daemon's database connection under a server that kills idle transactions.

Production's shared Postgres runs with ``idle_in_transaction_session_timeout = 10s``. A
SELECT without a commit before a slow model load left a transaction open, the server
closed the session, and the worker loop never reconnected. These tests give the worker's
connections a 1-second limit and an engine slower than that.
"""

from __future__ import annotations

import json
import threading
import time
import wave
from pathlib import Path

import psycopg2
import psycopg2.extensions
import psycopg2.extras
import pytest

from specivo_speech.engines.model_manager import ModelManager
from specivo_speech.queue import claims
from specivo_speech.workers import daemon as worker
from tests.test_daemon_worker import DSN, _create_file, _create_queue

SHORT_TIMEOUT_DSN = DSN + " options='-c idle_in_transaction_session_timeout=1000'"
CFG = claims.RecoveryConfig(heartbeat_secs=30, stale_secs=300, max_retries=2, backoff_secs=60, backoff_max_secs=3600)
IDLE = psycopg2.extensions.TRANSACTION_STATUS_IDLE


def _plain():
    return psycopg2.connect(DSN, cursor_factory=psycopg2.extras.RealDictCursor)


@pytest.fixture
def conn():
    c = _plain()
    with c.cursor() as cur:
        cur.execute("TRUNCATE logs, files, queues, settings RESTART IDENTITY CASCADE")
        cur.execute("""
            INSERT INTO settings (key, value) VALUES
                ('daemon_status', 'idle'), ('models_loaded', 'false'),
                ('current_file_id', ''), ('log_retention_days', '30'),
                ('default_language', 'auto'),
                ('default_quality', 'best'), ('default_model', 'gigaam-v4-ctc'),
                ('delete_source_after_complete', 'false')
        """)
    c.commit()
    yield c
    c.close()


class Factory:
    """conn_factory for the worker: short idle-in-transaction limit, connections recorded."""

    def __init__(self) -> None:
        self.conns: list = []

    def __call__(self):
        c = psycopg2.connect(SHORT_TIMEOUT_DSN, cursor_factory=psycopg2.extras.RealDictCursor)
        self.conns.append(c)
        return c

    def open_statuses(self) -> list[int]:
        return [c.get_transaction_status() for c in self.conns if not c.closed]


class SlowEngine:
    """Loads and transcribes for longer than the server's idle-in-transaction limit."""

    def __init__(self, factory: Factory, secs: float = 1.5, on_transcribe=None) -> None:
        self.factory, self.secs, self.on_transcribe = factory, secs, on_transcribe
        self.statuses: list[int] = []

    def load(self, spec, device, compute_type, hf_token, diarize_device=None):
        self.statuses += self.factory.open_statuses()
        time.sleep(self.secs)

    def unload(self):
        pass

    def transcribe(self, filepath, language, diarize_method):
        self.statuses += self.factory.open_statuses()
        if self.on_transcribe:
            self.on_transcribe()
        time.sleep(self.secs)
        return {
            "result": {
                "segments": [
                    {
                        "start": 0.0,
                        "end": 1.0,
                        "text": "a b",
                        "text_raw": "a b",
                        "words": [
                            {"w": "a", "start": 0.0, "end": 0.4, "conf": None},
                            {"w": "b", "start": 0.5, "end": 1.0, "conf": None},
                        ],
                    }
                ]
            },
            "detected_language": "en",
            "model_name": "fake",
            "duration_secs": 1.0,
        }


def _wav(path: Path) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000)
    return path


def _file_with_audio(
    conn, tmp_path: Path, name: str = "a.wav", position: int = 0, queue_id: str | None = None
) -> tuple[str, str]:
    q = queue_id or _create_queue(conn, f"q-{name}")
    # created as completed, so a running loop cannot take it before its path is set
    f = _create_file(conn, q, name, position=position, status="completed")
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE files SET stored_path = %s, status = 'pending' WHERE id = %s", (str(_wav(tmp_path / name)), f)
        )
    conn.commit()
    return q, f


def _status(conn, file_id: str) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT status::text AS status, retry_count, error_message FROM files WHERE id = %s", (file_id,))
        row = dict(cur.fetchone())
    conn.commit()
    return row


class Loop:
    def __init__(self, factory: Factory, engine: SlowEngine, tmp_path: Path) -> None:
        self.flag = threading.Event()
        manager = ModelManager("cpu", "int8", None, engine_factory=lambda name: engine)
        self.thread = threading.Thread(
            target=worker.run_worker_loop,
            daemon=True,
            kwargs=dict(
                conn_factory=factory,
                manager=manager,
                device="cpu",
                compute_type="int8",
                transcripts_dir=tmp_path / "transcripts",
                uploads_dir=tmp_path,
                shutdown_flag=self.flag,
                recovery=CFG,
                idle_sleep=0.05,
                reconnect_delay=0.05,
            ),
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.flag.set()
        self.thread.join(timeout=10)


def _wait_for(cond, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert cond(), "condition not reached"


def _terminate(pid: int) -> None:
    admin = _plain()
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
    admin.close()


def test_slow_model_load_and_transcription_survive_idle_transaction_limit(conn, tmp_path):
    q, f = _file_with_audio(conn, tmp_path)
    factory = Factory()
    engine = SlowEngine(factory)

    with Loop(factory, engine, tmp_path):
        _wait_for(lambda: _status(conn, f)["status"] in ("completed", "failed"))

    assert _status(conn, f)["status"] == "completed", _status(conn, f)
    # no connection of the worker had a transaction open while the engine worked
    assert engine.statuses and all(s == IDLE for s in engine.statuses), engine.statuses
    with conn.cursor() as cur:
        cur.execute("SELECT transcript_path FROM files WHERE id = %s", (f,))
        transcript = json.loads(Path(cur.fetchone()["transcript_path"]).read_text())
        assert len(transcript["segments"]) == 1
        cur.execute("SELECT status::text AS s FROM queues WHERE id = %s", (q,))
        assert cur.fetchone()["s"] == "completed"
    conn.commit()


def test_loop_reconnects_after_the_server_drops_its_connection(conn, tmp_path):
    factory = Factory()
    engine = SlowEngine(factory, secs=0.05)

    with Loop(factory, engine, tmp_path):
        _wait_for(lambda: factory.conns)
        time.sleep(0.2)  # the loop is polling
        _terminate(factory.conns[0].get_backend_pid())
        time.sleep(0.2)
        _, f = _file_with_audio(conn, tmp_path)
        _wait_for(lambda: _status(conn, f)["status"] == "completed")

    assert factory.conns[0].closed


def test_failure_is_recorded_after_the_connection_was_lost_mid_file(conn, tmp_path):
    factory = Factory()

    def kill_worker_connection_and_fail():
        _terminate(factory.conns[0].get_backend_pid())
        raise RuntimeError("engine crashed")

    engine = SlowEngine(factory, secs=0.05, on_transcribe=kill_worker_connection_and_fail)
    _, f = _file_with_audio(conn, tmp_path)

    with Loop(factory, engine, tmp_path):
        _wait_for(lambda: _status(conn, f)["status"] != "converting" and _status(conn, f)["retry_count"] == 1)

    row = _status(conn, f)
    assert row["status"] == "pending"  # retry scheduled, not stuck in converting
    assert "RuntimeError: engine crashed" in row["error_message"]


def test_transaction_helper_restores_autocommit_and_rolls_back(conn):
    from specivo_speech.store import db

    c = db.connect(_plain)
    try:
        q = _create_queue(conn, "tx")
        with pytest.raises(RuntimeError):
            with db.transaction(c), c.cursor() as cur:
                cur.execute("UPDATE queues SET priority = 1 WHERE id = %s", (q,))
                raise RuntimeError("abort")
        assert c.autocommit is True
        with c.cursor() as cur:
            cur.execute("SELECT priority FROM queues WHERE id = %s", (q,))
            assert cur.fetchone()["priority"] == 100  # rolled back
        assert c.get_transaction_status() == IDLE
    finally:
        c.close()
