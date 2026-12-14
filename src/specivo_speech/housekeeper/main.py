"""The housekeeper process: ``specivo-speech housekeeper``. Added in 0.2.0.

The one process of a deployment that makes outbound calls and deletes by time:

- **webhook delivery** (``webhooks.dispatch``; off with ``WEBHOOK_DELIVERY_ENABLED=false``,
  or when ``SPEECH_SECRET_KEY`` is not set);
- **fetch by URL** (``housekeeper.url_fetch``, added in 0.4.0; on with ``URL_FETCH_ENABLED``
  and ``SPEECH_SECRET_KEY``);
- the **retention sweep** (``housekeeper.retention``: expiry, receipts, idempotency keys,
  old deliveries, tenant purges) every ``HOUSEKEEPER_SWEEP_SECS``;
- the **blob sweep** (``blob.sweep``: orphaned blobs) every ``BLOB_SWEEP_SECS``;
- the **deployment-wide gauges** of the queue, the workers and the webhook backlog
  (``housekeeper.gauges``), read with its heartbeat every 15 seconds.

It loads no model and runs no job; it needs the database, the blob store and (for
webhooks) a way out to the receivers. Run one or more: each sweep run holds a lease
(``store.leases``: one housekeeper sweeps per interval, also through a transaction pooler),
and the delivery claims are leased.
Lease recovery of jobs stays in the daemons, so jobs come back without a housekeeper.

Like the daemons it registers a row in ``workers`` (``kind = housekeeper``) and keeps
its heartbeat; the operator status (``GET /v1/admin/status``) lists it, in state
``error`` after a retention run in which a step failed. SIGTERM and SIGINT stop it: the sweeps
end between items, attempts in flight finish (each bounded by ``WEBHOOK_TIMEOUT_SECS``),
the row is marked stopped, exit code 0. A signal during the start (waiting for the
database) stops it the same way.
"""

from __future__ import annotations

import logging
import signal
import socket
import threading
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

from specivo_speech.core import logs, observability
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.ids import new_id
from specivo_speech.core.release import release_version
from specivo_speech.core.settings import HousekeeperSettings
from specivo_speech.housekeeper.gauges import QUEUE_GAUGES_SECS, QueueGauges

log = logging.getLogger("housekeeper")

shutdown_flag = threading.Event()

# Worker row heartbeat, and the deployment-wide gauges read with it (housekeeper.gauges).
HEARTBEAT_SECS = QUEUE_GAUGES_SECS
# The first sweeps wait this long after the start: a housekeeper in a restart loop does
# not sweep each time.
FIRST_SWEEP_SECS = 60.0
# How long shutdown waits for a sweep to end its current item.
SWEEP_STOP_SECS = 15.0


def _handle_signal(signum: int, _frame: object) -> None:
    log.info("Received %s; stopping", signal.Signals(signum).name)
    shutdown_flag.set()


@contextmanager
def _shutdown_on_signals() -> Generator[None]:
    previous = {sig: signal.signal(sig, _handle_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main() -> None:
    """Run the housekeeper until SIGTERM or SIGINT."""
    settings = HousekeeperSettings()
    logs.configure("housekeeper", settings)
    with _shutdown_on_signals():
        run(settings, shutdown_flag)


def run(settings: HousekeeperSettings, stop: threading.Event) -> None:
    """Start, serve until ``stop`` is set, stop: ``serve`` as the whole process."""
    from specivo_speech.store.engine import dispose_sync
    from specivo_speech.store.migrate import wait_for_schema

    settings.require_database_password()
    log.info("Housekeeper starting")
    if not wait_for_schema(settings.migrate_on_start, stop):
        log.info("Stopped while starting")
        dispose_sync()
        return
    worker_id = _register()
    observability.HEARTBEATS.beat()
    observed = observability.start("housekeeper", settings, observability.HEARTBEATS.ready)
    try:
        _loops(settings, worker_id, stop)
    finally:
        observability.HEARTBEATS.stopped()
        observed.stop()
        dispose_sync()
    log.info("Housekeeper stopped")


def serve(settings: HousekeeperSettings, stop: threading.Event) -> None:
    """The housekeeper's loops until ``stop`` is set, inside a process that has prepared the
    database, its metrics and its logs (the local profile)."""
    _loops(settings, _register(), stop)


def _loops(settings: HousekeeperSettings, worker_id: uuid.UUID, stop: threading.Event) -> None:
    from specivo_speech.blob.factory import open_store

    gauges = QueueGauges(settings.inference_pool_names())
    running: list[Any] = []
    try:
        delivery = delivery_config(settings)
        fetching = url_fetch_config(settings)
        prime_metrics(webhooks=delivery is not None, url_fetch=fetching is not None)  # before any loop counts
        loops = [
            loop
            for loop in (
                _retention_sweep(
                    settings, open_store(settings), lambda ok: _set_state(worker_id, _HEALTH[ok]), str(worker_id)
                ),
                _blob_sweep(settings, open_store(settings), str(worker_id)),
            )
            if loop is not None
        ]
        for loop in loops:
            running.append(loop.start())
        if delivery is not None:
            running.append(webhook_loop(delivery))
        if fetching is not None:
            running.append(url_fetch_loop(fetching, open_store(settings)))
        _set_state(worker_id, "idle")
        gauges.refresh()
        while not stop.wait(HEARTBEAT_SECS):
            _heartbeat(worker_id)
            gauges.refresh()
    finally:
        _stop_all(running)
        _set_state(worker_id, "stopped")


# The worker row's state after a retention run: ``error`` while steps fail (the store or
# the database is unreachable), so ``GET /v1/admin/status`` shows a housekeeper that
# keeps its heartbeat but deletes nothing.
_HEALTH = {True: "idle", False: "error"}


def prime_metrics(*, webhooks: bool, url_fetch: bool = False) -> None:
    """The series this process exports, at 0 before its first run (``core.metrics.prime``):
    the retention sweep's deletions, the webhooks of suspended tenants and, with delivery on,
    the webhook attempts; with fetch by URL on, the fetch attempts."""
    from specivo_speech.housekeeper import gauges, retention

    retention.prime_metrics()
    gauges.prime_metrics()
    if url_fetch:
        from specivo_speech.housekeeper import url_fetch as fetching

        fetching.prime_metrics()
    if webhooks:
        from specivo_speech.webhooks import dispatch

        dispatch.prime_metrics()


def _stop_all(running: list[Any]) -> None:
    """Stop the loops at once, not one after the other: the longest of them bounds the
    stop (webhook attempts in flight, each within ``WEBHOOK_TIMEOUT_SECS``)."""
    threads = [
        threading.Thread(target=loop.stop, args=(SWEEP_STOP_SECS,), name=f"stop-{i}", daemon=True)
        for i, loop in enumerate(running)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def _register() -> uuid.UUID:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import workers

    worker_id = new_id()
    with begin() as conn:
        workers.register(
            conn,
            workers.NewWorker(id=worker_id, kind="housekeeper", host=socket.gethostname(), version=release_version()),
        )
    return worker_id


def _set_state(worker_id: uuid.UUID, state: str) -> None:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import workers

    try:
        with begin() as conn:
            workers.update_state(conn, worker_id, state=state)
    except Exception as exc:
        log.warning("Could not mark the housekeeper %s: %s", state, safe_error(exc))


def _heartbeat(worker_id: uuid.UUID) -> None:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import workers

    try:
        with begin() as conn:
            workers.heartbeat(conn, worker_id)
        observability.HEARTBEATS.beat()
    except Exception as exc:
        log.warning("Heartbeat failed: %s", safe_error(exc))


def _retention_sweep(
    settings: HousekeeperSettings,
    store: Any,
    on_result: Callable[[bool], None] | None = None,
    holder: str | None = None,
) -> Any:
    """The retention sweep loop (not started); ``on_result`` learns after each run
    whether every step succeeded. ``holder`` names this housekeeper in its lease."""
    from specivo_speech.blob.sweep import SweepLoop
    from specivo_speech.housekeeper.retention import RetentionSweeper, WebhookRetention
    from specivo_speech.store.leases import RETENTION_SWEEP, RunLease

    sweeper = RetentionSweeper(
        store,
        settings.retention_limits(),
        batch=settings.housekeeper_sweep_batch,
        max_secs=settings.housekeeper_sweep_max_secs,
        webhooks=WebhookRetention(
            keep_secs=settings.webhook_deliveries_keep_days * 86400,
            expiring_notice_secs=settings.webhook_file_expiring_hours * 3600,
        ),
    )
    sweeper.fetch_max_age_secs = url_fetch_max_age(settings)
    sweeper.on_result = on_result
    every = settings.housekeeper_sweep_secs
    return SweepLoop(
        sweeper,
        every,
        first_after_secs=min(FIRST_SWEEP_SECS, every),
        lease=RunLease.for_run(RETENTION_SWEEP, settings.housekeeper_sweep_max_secs, holder),
        name="retention-sweep",
    )


def _blob_sweep(settings: HousekeeperSettings, store: Any, holder: str | None = None) -> Any:
    """The blob sweep loop (not started), or None when ``BLOB_SWEEP_SECS`` is 0."""
    from specivo_speech.blob.sweep import BlobSweeper, SweepLoop
    from specivo_speech.store.leases import BLOB_SWEEP, RunLease

    if settings.blob_sweep_secs <= 0:
        return None
    sweeper = BlobSweeper(
        store,
        grace_secs=settings.blob_orphan_grace_secs,
        batch=settings.blob_sweep_batch,
        max_secs=settings.blob_sweep_max_secs,
    )
    return SweepLoop(
        sweeper,
        settings.blob_sweep_secs,
        first_after_secs=min(FIRST_SWEEP_SECS, settings.blob_sweep_secs),
        lease=RunLease.for_run(BLOB_SWEEP, settings.blob_sweep_max_secs, holder),
    )


def delivery_config(settings: HousekeeperSettings) -> Any:
    """The webhook delivery's configuration, or None when it is off:
    WEBHOOK_DELIVERY_ENABLED=false, or SPEECH_SECRET_KEY not set (it could sign nothing:
    it leaves the deliveries pending instead of spending their attempts)."""
    if not settings.webhook_delivery_enabled:
        log.info("Webhook delivery is off (WEBHOOK_DELIVERY_ENABLED=false)")
        return None
    from specivo_speech.webhooks.dispatch import DeliveryConfig

    config = DeliveryConfig.from_settings(settings)
    if config.box is None:
        log.warning("Webhook delivery is off: SPEECH_SECRET_KEY is not set")
        return None
    return config


def webhook_loop(config: Any) -> Any:
    """The webhook loop of ``config``, started (``webhooks.dispatch``)."""
    from specivo_speech.webhooks.dispatch import Dispatcher

    return Dispatcher(config).start()


def url_fetch_config(settings: HousekeeperSettings) -> Any:
    """The fetch-by-URL loop's configuration, or None when it is off (``URL_FETCH_ENABLED``
    false, or no ``SPEECH_SECRET_KEY``)."""
    from specivo_speech.housekeeper.url_fetch import fetch_config

    return fetch_config(settings)


def url_fetch_loop(config: Any, store: Any) -> Any:
    """The fetch-by-URL loop of ``config``, started (``housekeeper.url_fetch``)."""
    from specivo_speech.housekeeper.url_fetch import Fetcher

    return Fetcher(config, store).start()


def url_fetch_max_age(settings: HousekeeperSettings) -> float:
    """How long the retention sweep lets a fetch by URL stay pending (it runs whether or not
    the fetch loop does)."""
    from specivo_speech.housekeeper.url_fetch import max_age_secs

    return max_age_secs(settings)
