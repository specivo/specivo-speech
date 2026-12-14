"""The process of the local profile: start, serve on the loopback interface, stop.

Start: the data directory and its lock, the settings made from it, the schema, the API key,
what an earlier process left running (its jobs go back to the queue at once: the lock says no
other worker lives), the models, the workers, the server. A signal stops the server and lets
the workers hand back or finish their job, as on a server; a second one does not wait for it.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import uvicorn

from specivo_speech.core import logs, metrics, observability, settings_local, spool
from specivo_speech.core.server_logs import uvicorn_log_config
from specivo_speech.core.settings import (
    ConfigurationError,
    DaemonSettings,
    HousekeeperSettings,
    RealtimeSettings,
    get_settings,
    load_daemon_settings,
)
from specivo_speech.local import credentials
from specivo_speech.local.datadir import DataDir, DataDirError

if TYPE_CHECKING:
    from specivo_speech.local.workers import Workers

log = logging.getLogger("local")

# The only address: the key of this profile, and its lack of TLS, are for this computer.
HOST = "127.0.0.1"
# How long open requests may take to finish once the process stops.
_DRAIN_SECS = 5


class Stop:
    """The process's signal handler, and what it sets: ``requested``, then ``hurry``. A worker
    that failed and the end of the server set ``requested`` too; ``signalled`` is a signal's."""

    def __init__(self) -> None:
        self.requested, self.hurry = threading.Event(), threading.Event()
        self.signalled = False
        # Ends the server, also one that is still starting (its own handler comes later).
        self.end_server: Callable[[], None] = lambda: None

    def handle(self, signum: int, _frame: Any = None) -> None:
        name = signal.Signals(signum).name
        if self.requested.is_set():
            log.info("Received %s again; handing the current job back now", name)
            self.hurry.set()
            return
        log.info("Received %s; stopping", name)
        self.signalled = True
        self.requested.set()
        self.end_server()

    @contextmanager
    def on_signals(self) -> Generator[None]:
        previous = {sig: signal.signal(sig, self.handle) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


class _Server(uvicorn.Server):
    """uvicorn under the process's handler: it takes the signals while it serves, and would
    raise them again when it is done. ``greeting`` is printed once it answers."""

    def __init__(self, config: uvicorn.Config, stop: Stop, greeting: str) -> None:
        super().__init__(config)
        self._stop, self._greeting = stop, greeting
        stop.end_server = self.end

    def end(self) -> None:
        self.should_exit = True

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if not self.started:
            return
        if self.should_exit:  # a signal during the start: uvicorn leaves now, without the app's shutdown
            await self.shutdown(sockets)
        else:
            print(self._greeting, flush=True)

    def handle_exit(self, sig: int, frame: Any) -> None:
        self._stop.handle(sig, frame)
        self.force_exit = self._stop.hurry.is_set()


def run(data_dir: Path | None, port: int) -> int:
    """Serve until SIGTERM or SIGINT; the exit code."""
    stop = Stop()
    with stop.on_signals(), _bound(port) as listener, _opened(data_dir) as data:
        credentials.ensure_api_key(data)
        return _serve(data, listener, stop)


def _bound(port: int) -> socket.socket:
    """The server's socket, listening: a port in use ends the start before any work, and no
    other program can take the port while the models load. Who connects meanwhile waits."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((HOST, port))
        listener.listen()
    except (OSError, OverflowError) as exc:
        listener.close()
        reason = exc.strerror if isinstance(exc, OSError) else "no such port"
        raise ConfigurationError(f"cannot listen on {HOST}:{port} ({reason}): choose another --port") from None
    return listener


def rotate_key(data_dir: Path | None) -> Path:
    """Put a new key in the key file (its path is returned) and revoke the old one."""
    with _opened(data_dir) as data:
        credentials.rotate_api_key(data)
        return data.api_key


def attach(data_dir: Path | None) -> None:
    """Let a command work on the data directory, whether the service runs or not."""
    data = DataDir.at(data_dir)
    if not data.database.exists():
        raise DataDirError(f"no data in {data.path}: start `specivo-speech local` once first")
    data.check()
    settings_local.apply(data.path, credentials.secret_key(data))


@contextmanager
def _opened(data_dir: Path | None) -> Generator[DataDir]:
    """The data directory, locked, with the settings made from it and the schema current."""
    from specivo_speech.store import engine

    os.umask(0o077)  # every file of this process is its user's alone
    data = DataDir.at(data_dir)
    data.create()
    with data.locked():
        settings_local.apply(data.path, credentials.secret_key(data))
        logs.configure("local", load_daemon_settings())
        _prepare_database(data)
        try:
            yield data
        finally:
            engine.dispose_sync()


def _prepare_database(data: DataDir) -> None:
    """The schema, current; a database that cannot be used ends the start with one line."""
    from sqlalchemy.exc import DatabaseError

    from specivo_speech.store import migrate, sqlite

    try:
        migrate.prepare_schema(True)
    except (migrate.MigrationError, sqlite.SQLiteError) as exc:
        raise DataDirError(f"cannot use {data.database}: {exc}") from None
    except DatabaseError as exc:
        raise DataDirError(f"cannot use {data.database}: {exc.orig}") from None


def _serve(data: DataDir, listener: socket.socket, stop: Stop) -> int:
    from specivo_speech.media import runner
    from specivo_speech.workers import daemon_main

    settings = load_daemon_settings()
    workers = _workers(settings, stop)
    address = f"http://{HOST}:{listener.getsockname()[1]}"
    server = _Server(_server_config(workers.manager), stop, f"Specivo Speech: {address}\nAPI key: in {data.api_key}")
    workers.on_failure = server.end
    observability.HEARTBEATS.max_age_secs = workers.config.lease_secs
    observed = observability.start("local", settings)
    metrics.track_memory("local")
    daemon_main.prime_metrics(workers.config.pools, workers.manager)
    try:
        if not stop.requested.is_set():  # no signal yet; a later one ends the server's start too
            workers.start()
            server.run(sockets=[listener])
    finally:
        stop.requested.set()  # also when the server ended by itself
        workers.join()
        if runner.kill_all():
            log.warning("Killed media tools still running at shutdown")
        observed.stop()
    log.info("Stopped")
    code = 0 if (server.started or stop.signalled) and not workers.failed else 1
    if workers.abandoned:
        logging.shutdown()
        os._exit(code)
    return code


def _workers(settings: DaemonSettings, stop: Stop) -> Workers:
    """The workers, not started: the jobs of an earlier process taken over, the models loaded."""
    from specivo_speech.core import pools
    from specivo_speech.local.workers import Workers
    from specivo_speech.media import sandbox
    from specivo_speech.queue import recovery
    from specivo_speech.queue.config import QueueConfig
    from specivo_speech.workers import daemon_main

    if settings.media_sandbox == "off":
        log.warning(sandbox.OFF_WARNING)
    housekeeper = HousekeeperSettings()  # a bad value ends the start here, not a thread later
    config = replace(QueueConfig.from_settings(settings), pools=(pools.INFERENCE, pools.MEDIA), only_process=True)
    if recovered := recovery.take_over(config.max_lease_losses):
        log.info("Queued %d jobs again that the last process left running", recovered)
    manager, encoders = daemon_main.prepare(settings, config)
    return Workers(settings, housekeeper, config, manager, encoders, stop.requested, stop.hurry, lambda: None)


def _server_config(manager: Any) -> uvicorn.Config:
    from specivo_speech.api.main import check_catalogue
    from specivo_speech.local.app import build_app
    from specivo_speech.realtime.pinned import build_shared

    settings = get_settings()
    spool.use_directory(settings.upload_spool_dir)
    check_catalogue(settings)
    recognize = RealtimeSettings()
    try:
        models = build_shared(recognize, manager)
    except ValueError as exc:
        raise ConfigurationError(f"REALTIME_MODELS: {exc}") from None
    return uvicorn.Config(
        build_app(models, recognize),
        access_log=False,
        log_config=uvicorn_log_config(recognize),
        proxy_headers=False,
        timeout_graceful_shutdown=_DRAIN_SECS,
    )
