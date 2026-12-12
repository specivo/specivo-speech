"""The batch daemon installs its signal handlers when it runs, not when it is imported."""

from __future__ import annotations

import signal
import subprocess
import sys
import time

import pytest

from specivo_speech.workers import daemon_main

# Also run through PgBouncer (make test-pgbouncer).
pytestmark = pytest.mark.pgbouncer

_CHECK_IMPORT = """
import signal
before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
import specivo_speech.workers.daemon_main
after = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
print("unchanged" if after == before else f"changed: {after!r}")
"""


def test_importing_the_daemon_leaves_signal_handlers_alone() -> None:
    """In a fresh process, where nothing imported the daemon before."""
    done = subprocess.run(
        [sys.executable, "-c", _CHECK_IMPORT], capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "unchanged"


def test_main_installs_the_handlers_while_it_runs_and_restores_them(monkeypatch: pytest.MonkeyPatch) -> None:
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    during: list[tuple] = []
    monkeypatch.setattr(
        daemon_main, "_run", lambda: during.append((signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)))
    )
    daemon_main.main()
    assert during == [(daemon_main._handle_signal, daemon_main._handle_signal)]
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) == before


def test_a_signal_requests_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    flag = daemon_main.shutdown_flag
    flag.clear()

    def run() -> None:
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(daemon_main, "_run", run)
    try:
        daemon_main.main()
        assert flag.is_set()
    finally:
        flag.clear()


def test_handlers_are_restored_when_the_daemon_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    before = signal.getsignal(signal.SIGTERM)

    def run() -> None:
        raise RuntimeError("model failed to load")

    monkeypatch.setattr(daemon_main, "_run", run)
    with pytest.raises(RuntimeError):
        daemon_main.main()
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_second_signal_asks_to_hand_back_at_once() -> None:
    daemon_main.shutdown_flag.clear()
    daemon_main.hurry_flag.clear()
    try:
        daemon_main._handle_signal(signal.SIGTERM, None)
        assert daemon_main.shutdown_flag.is_set() and not daemon_main.hurry_flag.is_set()
        daemon_main._handle_signal(signal.SIGINT, None)
        assert daemon_main.hurry_flag.is_set()
    finally:
        daemon_main.shutdown_flag.clear()
        daemon_main.hurry_flag.clear()


def test_a_signal_while_waiting_for_the_database_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model used, no worker loop: _run returns (exit code 0)."""
    from sqlalchemy.exc import OperationalError

    from specivo_speech.store import migrate

    waits = {"n": 0}

    def not_ready(migrate_on_start: bool) -> None:
        waits["n"] += 1
        daemon_main.shutdown_flag.set()  # SIGTERM arrives while PostgreSQL is not ready
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(migrate, "prepare_schema", not_ready)

    class NoModels:
        """The host is made before the wait (it loads nothing); nothing may use it."""

        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"must not touch the models: {name}")

    monkeypatch.setattr(daemon_main, "_model_pool", lambda settings: NoModels())
    monkeypatch.setenv("ENVIRONMENT", "development")
    started = time.monotonic()
    try:
        daemon_main._run()
    finally:
        daemon_main.shutdown_flag.clear()
    assert waits["n"] == 1 and time.monotonic() - started < 2
