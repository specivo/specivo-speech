"""Wake-ups for waiting workers: a notification per pool when a job becomes claimable.

On PostgreSQL the repositories send ``NOTIFY`` on the channel ``speech_jobs_<pool>``
with the transaction that queued the job, so it reaches the listeners at commit and
never for a rolled-back insert. A worker listens with ``PgListener`` on a dedicated
connection of its own (outside the pool) and polls as a fallback. Other dialects send
nothing here: the single-user local profile wakes its worker in-process, and every
worker polls anyway.

``LISTEN`` needs a session connection: behind a transaction pooler, turn it off
(``QUEUE_LISTEN=false``) and rely on polling. Sending (``pg_notify`` inside the
transaction) works through such a pooler too.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Connection, Engine, func, select

from specivo_speech.core.settings import POOL_NAME_PATTERN

log = logging.getLogger("store.notify")

CHANNEL_PREFIX = "speech_jobs_"
_DRAIN_SECS = 0.01


def channel(pool: str) -> str:
    """The notification channel of ``pool``; refuses names that are not plain identifiers."""
    if re.fullmatch(POOL_NAME_PATTERN, pool) is None:
        raise ValueError(f"not a pool name: {pool!r}")
    return CHANNEL_PREFIX + pool


def wake(conn: Connection, pool: str) -> None:
    """Tell the workers of ``pool`` that a job may be claimable (delivered at commit)."""
    if conn.dialect.name == "postgresql":
        conn.execute(select(func.pg_notify(channel(pool), "")))


class PgListener:
    """``LISTEN`` on the channels of some pools over a connection outside the pool.

    ``wait(timeout)`` returns True as soon as a notification arrives (and drains the
    ones queued behind it), False after ``timeout``. A broken connection is closed and
    reopened on the next call; the error goes to the caller, who then waits by polling.
    """

    def __init__(self, engine: Engine, pools: Sequence[str]) -> None:
        self._engine = engine
        self._channels = [channel(p) for p in pools]
        self._conn: Any = None

    def _connect(self) -> Any:
        from psycopg import sql

        pooled = self._engine.raw_connection()
        conn = pooled.driver_connection
        pooled.detach()  # ours from now on; never returned to the pool
        if conn is None:
            raise RuntimeError("no driver connection")
        conn.autocommit = True
        for name in self._channels:
            conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(name)))
        log.info("Listening for new jobs on %s", ", ".join(self._channels))
        return conn

    def wait(self, timeout: float) -> bool:
        if self._conn is None:
            self._conn = self._connect()
        try:
            woken = any(True for _ in self._conn.notifies(timeout=timeout, stop_after=1))
            if woken:
                # Drain what queued up behind it (one claim answers them all). A second
                # generator only after the first is closed: each holds the connection lock.
                for _ in self._conn.notifies(timeout=_DRAIN_SECS):
                    pass
            return woken
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                log.debug("Closing the listener connection failed: %s", exc)
