"""The deployment-wide gauges, read from the database by the housekeeper.

Every ``QUEUE_GAUGES_SECS`` (15 s) the housekeeper reads the open jobs by pool, the live
workers and the webhooks that wait, and sets ``speech_jobs_queued``,
``speech_jobs_running``, ``speech_queued_audio_seconds``,
``speech_queue_oldest_wait_seconds``, ``speech_job_expired_leases``,
``speech_workers_alive``, ``speech_webhook_pending`` and ``speech_webhook_suspended``
(``core.metrics``). One read
per interval whatever the number of API replicas or workers; several housekeepers each
export the same values (take ``max`` across them in a query).

A pool that had series and has no open job or live worker any more is set to 0, not
dropped, so a graph falls to zero instead of stopping. The waits are measured on the
database's clock.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import Connection

from specivo_speech.core import metrics, pools
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import clock, jobs, outbox, webhook_deliveries, workers
from specivo_speech.store.repos.workers import LIVE_WORKER_SECS

log = logging.getLogger("housekeeper.gauges")

QUEUE_GAUGES_SECS = 15.0

# ``speech_webhook_suspended{kind}``.
DELIVERIES = "deliveries"
EVENTS = "events"


def prime_metrics() -> None:
    """``speech_webhook_suspended`` of both kinds at 0."""
    metrics.prime(metrics.WEBHOOK_SUSPENDED, [(DELIVERIES,), (EVENTS,)])


class QueueGauges:
    """Sets the gauges from one read; remembers the label sets it has set."""

    def __init__(self, inference_pools: Iterable[str] = ()) -> None:
        """``inference_pools``: those of ``INFERENCE_POOLS``, exported at 0 before their first job."""
        self._pools: set[str] = {pools.MEDIA, pools.INFERENCE, *inference_pools}
        self._workers: set[tuple[str, str]] = set()

    def refresh(self) -> bool:
        """One read and the gauges set; False when the database failed (logged)."""
        try:
            with begin() as conn:
                self._set(conn)
        except Exception as exc:
            log.warning("Queue gauges not read: %s", type(exc).__name__)
            return False
        return True

    def _set(self, conn: Connection) -> None:
        load = jobs.load_by_pool(conn)
        live = workers.list_live(conn, LIVE_WORKER_SECS)
        now = clock.now(conn)
        pending = webhook_deliveries.count_pending(conn)
        suspended = {DELIVERIES: webhook_deliveries.count_suspended(conn), EVENTS: outbox.count_suspended(conn)}
        self._pools |= {metrics.label(name) for name in load}
        empty = jobs.PoolLoad()
        for name in self._pools:
            pool = load.get(name, empty)
            metrics.JOBS_QUEUED.labels(name).set(pool.queued)
            metrics.JOBS_RUNNING.labels(name).set(pool.running)
            metrics.QUEUED_AUDIO.labels(name).set(pool.queued_audio_ms / 1000)
            metrics.OLDEST_WAIT.labels(name).set(pool.oldest_wait_secs(now))
            metrics.EXPIRED_LEASES.labels(name).set(pool.expired_leases)
        alive: dict[tuple[str, str], int] = {}
        for worker in live:
            for name in worker.pools or [""]:
                key = (metrics.label(name), metrics.label(worker.kind))
                alive[key] = alive.get(key, 0) + 1
        self._workers |= set(alive)
        for key in self._workers:
            metrics.WORKERS_ALIVE.labels(*key).set(alive.get(key, 0))
        metrics.WEBHOOK_PENDING.set(pending)
        for kind, count in suspended.items():
            metrics.WEBHOOK_SUSPENDED.labels(kind).set(count)
