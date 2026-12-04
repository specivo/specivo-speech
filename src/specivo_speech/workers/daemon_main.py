"""Daemon entry point: prepare the schema, register, load the model, run the worker loop.

Each start registers a new row in ``workers`` (a fresh id); jobs claimed under an
earlier id come back to the queue when their lease runs out.
"""

from __future__ import annotations

import logging
import signal
import socket
import sys
import threading
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import DaemonSettings, load_daemon_settings

log = logging.getLogger("daemon")

shutdown_flag = threading.Event()


def _handle_signal(signum: int, _frame: object) -> None:
    log.info("Received %s; requesting graceful shutdown", signal.Signals(signum).name)
    shutdown_flag.set()


@contextmanager
def _shutdown_on_signals() -> Generator[None]:
    """SIGTERM and SIGINT request a graceful shutdown while the daemon runs.

    Installed by ``main()``, not at import, so importing this module leaves the
    process's handlers alone; the previous handlers come back when the daemon stops.
    """
    previous = {sig: signal.signal(sig, _handle_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _version() -> str:
    try:
        return version("specivo-speech")
    except PackageNotFoundError:
        return "unknown"


def wait_for_schema(settings: DaemonSettings, max_wait_secs: float = 60) -> None:
    """Wait until PostgreSQL answers, then migrate or check the schema."""
    from sqlalchemy.exc import OperationalError

    from specivo_speech.store.migrate import prepare_schema

    deadline = time.monotonic() + max_wait_secs
    delay = 1.0
    while True:
        try:
            prepare_schema(settings.migrate_on_start)
            return
        except OperationalError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"PostgreSQL not ready after {max_wait_secs:.0f}s: {exc}") from exc
            log.info("Waiting for PostgreSQL (%.0fs left)", remaining)
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 10.0)


def _set_state(worker_id: uuid.UUID, state: str, models: list[str] | None = None) -> None:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import workers

    with begin() as conn:
        if models is None:
            workers.update_state(conn, worker_id, state=state, current_job_id=None)
        else:
            workers.update_state(conn, worker_id, state=state, current_job_id=None, models=models)


def main() -> None:
    """Run the daemon until SIGTERM or SIGINT."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    with _shutdown_on_signals():
        _run()


def _run() -> None:
    from specivo_speech.engines.model_manager import ModelManager
    from specivo_speech.queue.claims import RecoveryConfig
    from specivo_speech.registry import model_registry as reg
    from specivo_speech.store.engine import begin, dispose_sync
    from specivo_speech.store.repos import workers
    from specivo_speech.workers.daemon import Worker
    from specivo_speech.workers.transcribe_job import Dirs

    log.info("Daemon starting")
    settings = load_daemon_settings()
    settings.require_database_password()
    wait_for_schema(settings)

    worker_id = new_id()
    with begin() as conn:
        workers.register(
            conn,
            workers.NewWorker(
                id=worker_id, kind="inference", host=socket.gethostname(), version=_version(), pool="default"
            ),
        )
    manager = ModelManager(
        device=settings.device,
        compute_type=settings.compute_type,
        hf_token=settings.hf_token_value(),
        diarize_device=settings.diarize_device,
    )
    default_model = settings.default_model or reg.DEFAULT_MODEL_ID
    if settings.preload_model:
        _set_state(worker_id, "loading")
        log.info("Loading %s (device=%s, compute_type=%s)", default_model, settings.device, settings.compute_type)
        try:
            manager.ensure(default_model)
        except Exception as exc:
            log.exception("Fatal error loading the default model: %s", exc)
            _set_state(worker_id, "error", [])
            dispose_sync()
            sys.exit(1)
    else:
        # The first job loads its model: a bad model id or missing weights show up as
        # a failed (retried) job, not a dead daemon.
        log.info("PRELOAD_MODEL=false: the model loads with the first job")
    loaded = manager.current_id()
    _set_state(worker_id, "idle", [loaded] if loaded else [])

    worker = Worker(
        worker_id=worker_id,
        manager=manager,
        dirs=Dirs(uploads=Path(settings.uploads_dir), transcripts=Path(settings.transcripts_dir)),
        recovery=RecoveryConfig.from_env(),
        idle_unload_secs=settings.model_idle_unload_secs,
    )
    try:
        worker.run(shutdown_flag)
    finally:
        try:
            _set_state(worker_id, "stopped", [])
        except Exception as exc:
            log.warning("Could not mark the worker stopped: %s", exc)
        dispose_sync()
    log.info("Daemon stopped")


if __name__ == "__main__":
    main()
