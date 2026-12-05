"""Daemon entry point: prepare the schema, register, run the worker loop.

Each start registers a new row in ``workers`` (a fresh id) with its devices and the
catalogue models it can load (installed in ``MODELS_DIR``, adapter importable, device
listed); the heartbeat keeps that list current. Models load with the first job that
needs them (``WARM_MODELS`` at start) and stay loaded within the memory budget
(``engines.pool``); nothing is downloaded. A daemon whose pools are only ``media``
(``WORKER_POOLS=media``) is a media worker: it never loads a model, and its row says
``kind = media``. Besides the worker loop the
daemon runs the housekeeping loop that returns jobs with an expired lease to the queue
and, in threads of their own, the blob sweep and the webhook loop (``webhooks.dispatch``;
off with ``WEBHOOK_DELIVERY_ENABLED=false``). There is no separate housekeeper process
yet. Each daemon has its own scratch directory, ``<SCRATCH_DIR>/<worker id>/``.

SIGTERM and SIGINT stop claiming and hand the current job back (see ``workers.daemon``);
a second one hands it back without waiting for the grace period. A signal during the
start (waiting for the database) stops the daemon after the step in progress, with
exit code 0. If the job had to be left running, the process ends with ``os._exit(0)``
once the worker is marked stopped, so the abandoned thread cannot hold it. An invalid
catalogue overlay ends the start with exit code 2.

A daemon of the inference pool checks the models directory (``MODELS_DIR``) and points
every library cache at it before anything imports an ML library
(``core.models_dir.prepare``); a directory it cannot use ends the start with a message
that gives the fix.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from specivo_speech.core import pools
from specivo_speech.core.ids import new_id
from specivo_speech.core.release import release_version
from specivo_speech.core.settings import DaemonSettings, load_daemon_settings
from specivo_speech.queue.claims import report_state
from specivo_speech.queue.config import QueueConfig

log = logging.getLogger("daemon")

shutdown_flag = threading.Event()
# A second SIGTERM/SIGINT: do not wait for the grace period, hand the job back now.
hurry_flag = threading.Event()


class StartAborted(Exception):
    """A stop signal arrived while the daemon was still starting."""


def _handle_signal(signum: int, _frame: object) -> None:
    name = signal.Signals(signum).name
    if shutdown_flag.is_set():
        log.info("Received %s again; handing the current job back now", name)
        hurry_flag.set()
        return
    log.info("Received %s; requesting graceful shutdown", name)
    shutdown_flag.set()


def _check_stop() -> None:
    if shutdown_flag.is_set():
        raise StartAborted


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


def wait_for_schema(settings: DaemonSettings, max_wait_secs: float = 60) -> None:
    """Wait until PostgreSQL answers, then migrate or check the schema. A stop signal
    ends the wait (``StartAborted``)."""
    from sqlalchemy.exc import OperationalError

    from specivo_speech.store.migrate import prepare_schema

    deadline = time.monotonic() + max_wait_secs
    delay = 1.0
    while True:
        _check_stop()
        try:
            prepare_schema(settings.migrate_on_start)
            return
        except OperationalError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"PostgreSQL not ready after {max_wait_secs:.0f}s: {exc}") from exc
            log.info("Waiting for PostgreSQL (%.0fs left)", remaining)
            shutdown_flag.wait(min(delay, remaining))
            delay = min(delay * 2, 10.0)


def main() -> None:
    """Run the daemon until SIGTERM or SIGINT."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    with _shutdown_on_signals():
        _run()


def _media_only(config: QueueConfig) -> bool:
    return tuple(config.pools) == (pools.MEDIA,)


def _harden(settings: DaemonSettings, config: QueueConfig) -> None:
    """Non-dumpable process; the media tools' sandbox checked against the kernel. A
    daemon of the media pool without the sandbox it requires ends with exit code 1."""
    from specivo_speech.media import sandbox

    sandbox.harden_process(runs_tools=pools.MEDIA in config.pools)
    if pools.MEDIA not in config.pools:
        return
    try:
        sandbox.check(settings.media_sandbox)
    except sandbox.SandboxUnavailable as exc:
        log.error("%s", exc)
        sys.exit(1)


def _register(config: QueueConfig, settings: DaemonSettings, manager: Any) -> uuid.UUID:
    """A new row in ``workers``: pools, devices, and the models this worker can load."""
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import workers

    worker_id = new_id()
    devices = [{"device": settings.device, "compute_type": settings.compute_type}]
    if settings.diarize_device and settings.diarize_device != settings.device:
        devices.append({"device": settings.diarize_device, "stage": "diarization"})
    installed = manager.loadable() if manager is not None else []
    with begin() as conn:
        workers.register(
            conn,
            workers.NewWorker(
                id=worker_id,
                kind=pools.MEDIA if _media_only(config) else pools.INFERENCE,
                host=socket.gethostname(),
                version=release_version(),
                pool=",".join(config.pools),
                devices=devices if manager is not None else [],
                installed=installed,
            ),
        )
    if manager is not None:
        log.info("Models this worker can load: %s", ", ".join(installed) or "none (install them: models install)")
    return worker_id


def _model_pool(settings: DaemonSettings) -> Any:
    """The model pool over the catalogue (with the deployment's overlay), within the
    memory budget. Models load with the first job that needs them (``WARM_MODELS`` at
    start, see ``_load_warm``); nothing is downloaded."""
    from specivo_speech.engines.pool import Budget, ModelPool
    from specivo_speech.registry import catalogue

    budget = Budget.from_settings(settings.worker_memory_budget_mb, settings.worker_gpu_memory_budget_mb)
    log.info(
        "Model memory budget: %s (%s); aligners kept: %d",
        f"{budget.host_mb} MB" if budget.host_mb is not None else "no limit",
        budget.source,
        settings.aligners_kept,
    )
    return ModelPool(
        device=settings.device,
        compute_type=settings.compute_type,
        catalogue=catalogue.load(settings.models_overlay_dir),
        models_dir=settings.models_dir,
        diarize_device=settings.diarize_device,
        budget=budget,
        warm=settings.warm_model_ids(),
        aligners_kept=settings.aligners_kept,
    )


def _load_warm(manager: Any, warm: tuple[str, ...]) -> None:
    """``WARM_MODELS``: loaded before the worker registers, so its list of loadable
    models accounts for them. One that is unknown, not installed or too large for the
    budget ends the start with exit code 2."""
    if manager is None or not warm:
        return
    try:
        manager.load_warm()
    except Exception as exc:
        log.error("WARM_MODELS could not be loaded: %s", exc)
        sys.exit(2)


def _run() -> None:
    from specivo_speech.store.engine import dispose_sync

    log.info("Daemon starting")
    settings = load_daemon_settings()
    settings.require_database_password()
    worker_id: uuid.UUID | None = None
    config = QueueConfig.from_settings(settings)
    _harden(settings, config)
    if not _media_only(config):
        from specivo_speech.core import models_dir

        models_dir.prepare(settings)  # ModelsDirError: the command prints the fix and exits 2
    manager = None if _media_only(config) else _model_pool(settings)
    _load_warm(manager, settings.warm_model_ids())
    try:
        wait_for_schema(settings)
        worker_id = _register(config, settings, manager)
        _check_stop()
    except StartAborted:
        log.info("Stopped while starting")
        if worker_id is not None:
            _mark_stopped(worker_id)
        dispose_sync()
        return
    _serve(settings, config, worker_id, manager)


def _mark_stopped(worker_id: uuid.UUID) -> None:
    try:
        report_state(worker_id, "stopped", [])
    except Exception as exc:
        log.warning("Could not mark the worker stopped: %s", exc)


# The first blob sweep waits this long after the start: a daemon in a restart loop does not sweep each time.
_FIRST_BLOB_SWEEP_SECS = 60.0
# How long shutdown waits for a blob sweep to end its current store call.
_SWEEP_STOP_SECS = 15.0


def _blob_sweep(settings: DaemonSettings, blobs: Any) -> Any:
    """The blob sweep loop (not started), or None when ``BLOB_SWEEP_SECS`` is 0."""
    from specivo_speech.blob.sweep import BlobSweeper, SweepLoop

    if settings.blob_sweep_secs <= 0:
        return None
    sweeper = BlobSweeper(
        blobs,
        grace_secs=settings.blob_orphan_grace_secs,
        batch=settings.blob_sweep_batch,
        max_secs=settings.blob_sweep_max_secs,
    )
    return SweepLoop(
        sweeper, settings.blob_sweep_secs, first_after_secs=min(_FIRST_BLOB_SWEEP_SECS, settings.blob_sweep_secs)
    )


def _webhooks(settings: DaemonSettings) -> Any:
    """The webhook loop (``webhooks.dispatch``), unless WEBHOOK_DELIVERY_ENABLED=false or
    the daemon has no SPEECH_SECRET_KEY (it could sign nothing: it leaves the deliveries to
    daemons that can, instead of spending their attempts)."""
    if not settings.webhook_delivery_enabled:
        return None
    from specivo_speech.webhooks.dispatch import DeliveryConfig, Dispatcher

    config = DeliveryConfig.from_settings(settings)
    if config.box is None:
        log.warning("Webhook delivery is off in this daemon: SPEECH_SECRET_KEY is not set")
        return None
    return Dispatcher(config).start()


def _scratch_dir(settings: DaemonSettings, config: QueueConfig, worker_id: uuid.UUID) -> str:
    """This daemon's scratch directory; the directories of workers that no longer run
    (stopped, unknown, or not seen for two leases; untouched for a lease) are removed first."""
    from specivo_speech.blob import scratch
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import workers

    base = settings.scratch_base()
    try:
        with begin() as conn:
            live = {w.id for w in workers.list_live(conn, 2 * config.lease_secs)}
        scratch.remove_stale(base, live | {worker_id}, min_age_secs=config.lease_secs)
    except Exception as exc:
        log.warning("Could not clean the scratch directory: %s", str(exc).strip()[:200])
    return str(scratch.worker_dir(base, worker_id))


def _serve(settings: DaemonSettings, config: QueueConfig, worker_id: uuid.UUID, manager: Any) -> None:
    from specivo_speech.blob.factory import open_store
    from specivo_speech.media import runner
    from specivo_speech.media.policy import MediaPolicy
    from specivo_speech.queue.recovery import Housekeeper
    from specivo_speech.queue.wakeup import make_waiter
    from specivo_speech.store.engine import dispose_sync, sync_engine
    from specivo_speech.workers.daemon import Worker

    blobs = open_store(settings, scratch_dir=_scratch_dir(settings, config, worker_id))
    report_state(worker_id, "idle", manager.loaded_ids() if manager is not None else [])
    worker = Worker(
        worker_id=worker_id,
        manager=manager,
        blobs=blobs,
        config=config,
        waiter=make_waiter(config, sync_engine()),
        idle_unload_secs=settings.model_idle_unload_secs,
        hurry=hurry_flag,
        media_policy=MediaPolicy.from_settings(settings),
    )
    housekeeper = Housekeeper(config).start()
    webhooks = _webhooks(settings)
    sweep = _blob_sweep(settings, blobs)
    if sweep is not None:
        sweep.start()
    try:
        worker.run(shutdown_flag)
    finally:
        housekeeper.stop()
        if webhooks is not None:
            webhooks.stop()
        if sweep is not None:
            sweep.stop(_SWEEP_STOP_SECS)  # before the engine goes; a stuck one touches no database after
        worker.waiter.close()
        worker.finish_pending()
        if runner.kill_all():  # a tool of a job left running at shutdown
            log.warning("Killed media tools still running at shutdown")
        _mark_stopped(worker_id)
        dispose_sync()
    log.info("Daemon stopped")
    if worker.abandoned:
        logging.shutdown()
        os._exit(0)


if __name__ == "__main__":
    main()
