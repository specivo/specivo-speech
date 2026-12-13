"""Daemon entry point: prepare the schema, register, run the worker loop.

Each start registers a new row in ``workers`` (a fresh id) with its devices and the
catalogue models it can load (installed in ``MODELS_DIR``, adapter importable, device
listed); the heartbeat keeps that list current. Models load with the first job that
needs them (``WARM_MODELS`` at start) and stay loaded within the memory budget
(``engines.pool``); nothing is downloaded. A daemon whose pools are only ``media``
(``WORKER_POOLS=media``) is a media worker: it never loads a model, its row says
``kind = media``, and its metrics, log lines and spans name the process ``media``
(``core.pools.process_name``). Besides the worker loop the
daemon runs the lease recovery loop that returns jobs with an expired lease to the queue
(``queue.recovery``). It makes no outbound calls: webhook delivery, the blob sweep and
the retention sweeps run in the housekeeper process (``specivo_speech.housekeeper``,
since 0.2.0). Each daemon has its own scratch directory, ``<SCRATCH_DIR>/<worker id>/``.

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
import shutil
import signal
import socket
import sys
import threading
import uuid
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

from specivo_speech.core import logs, metrics, observability, pools
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.ids import new_id
from specivo_speech.core.release import release_version
from specivo_speech.core.settings import DaemonSettings, load_daemon_settings
from specivo_speech.queue.claims import report_state
from specivo_speech.queue.config import QueueConfig

log = logging.getLogger("daemon")

shutdown_flag = threading.Event()
# A second SIGTERM/SIGINT: do not wait for the grace period, hand the job back now.
hurry_flag = threading.Event()
# Set by any stop signal: an idle exit then ends with 0, as a signal always did.
signal_received = threading.Event()


class StartAborted(Exception):
    """A stop signal arrived while the daemon was still starting."""


def _handle_signal(signum: int, _frame: object) -> None:
    name = signal.Signals(signum).name
    signal_received.set()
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
    from specivo_speech.store.migrate import wait_for_schema as wait

    if not wait(settings.migrate_on_start, shutdown_flag, max_wait_secs):
        raise StartAborted


def main() -> None:
    """Run the daemon until SIGTERM or SIGINT."""
    settings = load_daemon_settings()
    logs.configure(pools.process_name(settings.pools()), settings)  # the rest (metrics, tracing) once registered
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
        log.error("%s", safe_error(exc))
        sys.exit(1)


def _encoders(settings: DaemonSettings, config: QueueConfig) -> frozenset[str] | None:
    """What this worker's ffmpeg has for the presets and custom formats (``media.encoders``; a daemon of the
    media pool only). None when the check failed: every preset is then tried, as before.

    It runs before the worker has its id, so in a scratch directory with an id of its own:
    a start killed meanwhile leaves one that a start after a lease removes (``_scratch_dir``)."""
    if pools.MEDIA not in config.pools:
        return None
    from specivo_speech.blob import scratch
    from specivo_speech.core.conversions import Availability, Preset, can_write, format_availability
    from specivo_speech.media import encoders

    base = settings.scratch_base()
    try:
        workdir = scratch.worker_dir(base, new_id())
        try:
            found = encoders.available(workdir)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    except Exception as exc:
        log.warning(
            "Could not ask ffmpeg for its encoders and muxers in %s: %s; every conversion preset and format is tried",
            base,
            safe_error(exc),
        )
        return None
    missing = sorted(str(preset) for preset in Preset if not can_write(found, preset))
    formats = [f"{c} in {m}" for (c, m), can in format_availability([found]).items() if can != Availability.AVAILABLE]
    if formats:
        log.warning("ffmpeg lacks the encoder or the muxer of these formats, which are refused: %s", ", ".join(formats))
    if missing:
        log.warning(
            "ffmpeg lacks the encoder or the muxer of these presets, which are refused: %s (found: %s)",
            ", ".join(missing),
            ", ".join(sorted(found)) or "none",
        )
    return found


def register(
    config: QueueConfig, settings: DaemonSettings, manager: Any, encoders: frozenset[str] | None = None
) -> uuid.UUID:
    """A new row in ``workers``: pools, devices, the models this worker can load and the
    preset encoders its ffmpeg has (``_encoders``)."""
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
                encoders=sorted(encoders) if encoders is not None else None,
            ),
        )
    if manager is not None:
        log.info("Models this worker can load: %s", ", ".join(installed) or "none (install them: models install)")
    return worker_id


def _model_pool(settings: DaemonSettings) -> Any:
    """The model pool over the catalogue (with the deployment's overlay), within the
    memory budget. Models load with the first job that needs them (``WARM_MODELS`` at
    start, see ``_load_warm``); nothing is downloaded."""
    from specivo_speech.engines.pool import GIGAAM_DECODE_BATCH_SIZE, Budget, ModelPool
    from specivo_speech.engines.threads import apply_torch_threads
    from specivo_speech.registry import catalogue

    apply_torch_threads(settings.torch_num_threads)  # before any model loads

    budget = Budget.from_settings(settings.worker_memory_budget_mb, settings.worker_gpu_memory_budget_mb)
    log.info(
        "Model memory budget: %s (%s); aligners kept: %d",
        f"{budget.host_mb} MB" if budget.host_mb is not None else "no limit",
        budget.source,
        settings.aligners_kept,
    )
    models = catalogue.load(settings.models_overlay_dir)
    return ModelPool(
        device=settings.device,
        compute_type=settings.compute_type,
        catalogue=models,
        remote=_remote_models(settings, models),
        models_dir=settings.models_dir,
        diarize_device=settings.diarize_device,
        budget=budget,
        warm=settings.warm_model_ids(),
        aligners_kept=settings.aligners_kept,
        whisper_batch_size=settings.whisper_batch_size,
        gigaam_batch_size=settings.gigaam_batch_size
        if settings.gigaam_batch_size is not None
        else GIGAAM_DECODE_BATCH_SIZE,
    )


def _remote_models(settings: DaemonSettings, models: Any) -> tuple[str, ...]:
    """The catalogue's remote models this worker registers: none unless
    ``REMOTE_ENGINES_ENABLED``; an entry an adapter here cannot run is logged and left out."""
    if not settings.remote_engines_enabled:
        return ()
    from specivo_speech.engines import remote

    for entry in models:
        if entry.location == "remote" and (why := remote.problem(entry)) is not None:
            log.error("Remote model %s is not offered: %s", entry.id, why)
    found = tuple(e.id for e in remote.runnable(models))
    log.info("Remote engines are on; remote models offered: %s", ", ".join(found) or "none")
    return found


def _load_warm(manager: Any, warm: tuple[str, ...]) -> None:
    """``WARM_MODELS``: loaded before the worker registers, so its list of loadable
    models accounts for them. One that is unknown, not installed or too large for the
    budget ends the start with exit code 2."""
    if manager is None or not warm:
        return
    try:
        manager.load_warm()
    except Exception as exc:
        log.error("WARM_MODELS could not be loaded: %s", safe_error(exc), exc_info=exc)
        sys.exit(2)


def prepare(settings: DaemonSettings, config: QueueConfig) -> tuple[Any, frozenset[str] | None]:
    """What the workers of this process need before they register: the process hardened and
    the sandbox checked, the models directory and the model pool with its warm models (None
    for a media worker), the preset encoders of its ffmpeg."""
    _harden(settings, config)
    if not _media_only(config):
        from specivo_speech.core import models_dir

        models_dir.prepare(settings)  # ModelsDirError: the command prints the fix and exits 2
    manager = None if _media_only(config) else _model_pool(settings)
    _load_warm(manager, settings.warm_model_ids())
    return manager, _encoders(settings, config)


def _run() -> None:
    from specivo_speech.store.engine import dispose_sync

    log.info("Daemon starting")
    settings = load_daemon_settings()
    settings.require_database_password()
    worker_id: uuid.UUID | None = None
    config = QueueConfig.from_settings(settings)
    manager, encoders = prepare(settings, config)
    try:
        wait_for_schema(settings)
        worker_id = register(config, settings, manager, encoders)
        _check_stop()
    except StartAborted:
        log.info("Stopped while starting")
        if worker_id is not None:
            mark_stopped(worker_id)
        dispose_sync()
        return
    _serve(settings, Registered(worker_id, config, manager, encoders))


def prime_metrics(worker_pools: Sequence[str], manager: Any) -> None:
    """The series this daemon exports, at 0 before its first job (``core.metrics.prime``):
    the queue's of its pools; with ``media`` the tool runs and the media seconds; with a
    model pool the model loads, stages and transcribed audio of every model it can load."""
    from specivo_speech.media import runner as media_runner
    from specivo_speech.pipeline import runner as stage_runner
    from specivo_speech.queue import primed
    from specivo_speech.workers.media_job import PREPARE

    primed.prime_metrics(worker_pools)
    if pools.MEDIA in worker_pools:
        media_runner.prime_metrics()
        metrics.prime_media_seconds([PREPARE, pools.CONVERSION, pools.EDIT])
        for kind in (pools.CONVERSION, pools.EDIT):
            metrics.prime_audio(kind, [None])
    if manager is not None:
        entries = manager.loadable_entries()
        manager.prime_metrics(entries)
        stage_runner.prime_metrics(entries, manager.device)
        metrics.prime_audio(pools.TRANSCRIPTION, [e.id for e in entries if e.kind == "recognizer"])
        remote_ids = tuple(getattr(manager, "remote", ()))
        if remote_ids:  # the calls to remote engines (``remote_call`` records, added in 0.4.0)
            metrics.prime_audio("remote_call", remote_ids, location="remote")


def mark_stopped(worker_id: uuid.UUID) -> None:
    try:
        report_state(worker_id, "stopped", [])
    except Exception as exc:
        log.warning("Could not mark the worker stopped: %s", safe_error(exc))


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
        log.warning("Could not clean the scratch directory: %s", safe_error(exc))
    return str(scratch.worker_dir(base, worker_id))


@dataclass(frozen=True)
class Registered:
    """A worker with its row in ``workers``: what its loops need (see ``prepare``)."""

    worker_id: uuid.UUID
    config: QueueConfig
    manager: Any
    encoders: frozenset[str] | None


def serve(settings: DaemonSettings, me: Registered, stop: threading.Event, hurry: threading.Event) -> tuple[bool, int]:
    """The loops of a registered worker until ``stop`` is set (``hurry``: without waiting for
    the job in progress). Whether a job's thread was left running (the process must then end
    with ``os._exit``), and the exit code the loop ends with (``Worker.exit_code``)."""
    from specivo_speech.blob.factory import open_store
    from specivo_speech.media.policy import MediaPolicy
    from specivo_speech.queue.recovery import LeaseRecovery
    from specivo_speech.queue.wakeup import make_waiter
    from specivo_speech.store.engine import sync_engine
    from specivo_speech.workers.daemon import Worker

    blobs = open_store(settings, scratch_dir=_scratch_dir(settings, me.config, me.worker_id))
    report_state(me.worker_id, "idle", me.manager.loaded_ids() if me.manager is not None else [])
    worker = Worker(
        worker_id=me.worker_id,
        manager=me.manager,
        blobs=blobs,
        config=me.config,
        waiter=make_waiter(me.config, sync_engine()),
        idle_unload_secs=settings.model_idle_unload_secs,
        idle_exit_secs=settings.idle_exit_after_secs,
        idle_exit_code=settings.idle_exit_code,
        hurry=hurry,
        media_policy=replace(MediaPolicy.from_settings(settings), encoders=me.encoders),
    )
    recovery = LeaseRecovery(me.config).start()
    try:
        worker.run(stop)
    finally:
        recovery.stop()
        worker.waiter.close()
        worker.finish_pending()
    return worker.abandoned, worker.exit_code


def _serve(settings: DaemonSettings, me: Registered) -> None:
    """``serve`` as the whole process: its metrics, and its end."""
    from specivo_speech.media import runner
    from specivo_speech.store.engine import dispose_sync

    observability.HEARTBEATS.max_age_secs = me.config.lease_secs
    observed = observability.start(pools.process_name(me.config.pools), settings, observability.HEARTBEATS.ready)
    metrics.track_memory(",".join(me.config.pools))
    prime_metrics(me.config.pools, me.manager)
    try:
        abandoned, code = serve(settings, me, shutdown_flag, hurry_flag)
    finally:
        if runner.kill_all():  # a tool of a job left running at shutdown
            log.warning("Killed media tools still running at shutdown")
        mark_stopped(me.worker_id)
        observed.stop()
        dispose_sync()
    log.info("Daemon stopped")
    if abandoned:
        logging.shutdown()
        os._exit(0)
    if code and not signal_received.is_set():
        raise SystemExit(code)


if __name__ == "__main__":
    main()
