"""How the daemon process ends: the idle exit code is the process's exit code, and a stop
signal wins over it (``workers.daemon_main._serve``). The observability and tracing set-up
is stubbed; the loops are replaced by ``serve`` returning what a real run returns."""

from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest

from specivo_speech.core import observability
from specivo_speech.workers import daemon_main


class _Abandoned(Exception):
    """Stands in for ``os._exit``, which must not run inside the test process."""


@pytest.fixture
def process(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The process around ``_serve``, with nothing real started."""
    monkeypatch.setattr(daemon_main, "signal_received", threading.Event())
    monkeypatch.setattr(daemon_main, "mark_stopped", lambda worker_id: None)
    monkeypatch.setattr(daemon_main, "prime_metrics", lambda pools, manager: None)
    monkeypatch.setattr(daemon_main.metrics, "track_memory", lambda pools: None)
    monkeypatch.setattr(observability, "start", lambda *args, **kwargs: SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr("specivo_speech.store.engine.dispose_sync", lambda: None)
    monkeypatch.setattr("specivo_speech.media.runner.kill_all", lambda: False)
    monkeypatch.setattr(os, "_exit", lambda code: (_ for _ in ()).throw(_Abandoned(code)))
    me = SimpleNamespace(
        worker_id="worker-test",
        config=SimpleNamespace(lease_secs=30, pools=("inference",)),
        manager=None,
    )
    return SimpleNamespace(me=me, settings=SimpleNamespace(), monkeypatch=monkeypatch)


def _serve_returning(process: SimpleNamespace, result: tuple[bool, int], *, signal_first: bool = False) -> None:
    def serve(settings, me, stop, hurry):
        if signal_first:
            daemon_main.signal_received.set()
        return result

    process.monkeypatch.setattr(daemon_main, "serve", serve)


def test_an_idle_exit_ends_the_process_with_the_idle_code(process: SimpleNamespace) -> None:
    _serve_returning(process, (False, 99))
    with pytest.raises(SystemExit) as ended:
        daemon_main._serve(process.settings, process.me)
    assert ended.value.code == 99


def test_a_stop_without_idleness_ends_the_process_quietly(process: SimpleNamespace) -> None:
    _serve_returning(process, (False, 0))
    assert daemon_main._serve(process.settings, process.me) is None


def test_a_stop_signal_wins_over_the_idle_code(process: SimpleNamespace) -> None:
    """A signal during an idle exit is a plain stop: the code is not used."""
    _serve_returning(process, (False, 99), signal_first=True)
    assert daemon_main._serve(process.settings, process.me) is None


def test_an_abandoned_job_ends_with_os_exit_zero(process: SimpleNamespace) -> None:
    _serve_returning(process, (True, 99))
    with pytest.raises(_Abandoned) as ended:
        daemon_main._serve(process.settings, process.me)
    assert ended.value.args == (0,)
