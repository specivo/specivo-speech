"""Wake-ups for waiting workers: a notification per pool when a job becomes claimable.

On PostgreSQL the repositories send ``NOTIFY`` on the channel ``speech_jobs_<pool>``
with the transaction that queued the job, so it reaches the listeners at commit and
never for a rolled-back insert. A worker listens with ``PgListener`` on a dedicated
connection of its own (outside the pool) and polls as a fallback.

On SQLite (the single-user local profile) the workers are threads of the process that
queued the job: ``InProcessWakeups`` wakes them, also at commit and never for a
rolled-back insert (``store.sqlite`` calls ``deliver`` and ``forget``).

``LISTEN`` needs a session connection: behind a transaction pooler
(``DATABASE_POOLER=transaction``) the workers do not listen and rely on polling
(``queue.wakeup``). Sending (``pg_notify`` inside the transaction) works through such a
pooler too. This module is the only place that may send ``LISTEN`` (the test suite's
statement check refuses it elsewhere).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import Connection, Engine, func, select

from specivo_speech.core.error_text import safe_error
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
    else:
        conn.info.setdefault(_TO_WAKE, set()).add(pool)


# In ``Connection.info``: the pools to wake when the open transaction commits (SQLite).
_TO_WAKE = "specivo_speech_wake"


class InProcessWakeups:
    """How often each pool was woken in this process. A waiter remembers the counts it has
    seen, so a wake-up between its last claim and its wait is not lost."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._counts: Counter[str] = Counter()

    def deliver(self, conn: Connection) -> None:
        """The transaction of ``conn`` commits: wake the pools it named."""
        woken = conn.info.pop(_TO_WAKE, None)
        if woken:
            with self._changed:
                self._counts.update(woken)
                self._changed.notify_all()

    @staticmethod
    def forget(conn: Connection) -> None:
        """The transaction of ``conn`` rolled back: it queued nothing."""
        conn.info.pop(_TO_WAKE, None)

    def seen(self, pools: Sequence[str]) -> dict[str, int]:
        with self._changed:
            return self._now(pools)

    def wait(self, seen: Mapping[str, int], timeout: float) -> dict[str, int] | None:
        """The new counts as soon as a pool of ``seen`` was woken since; None after ``timeout``."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while (now := self._now(tuple(seen))) == seen:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self._changed.wait(remaining):
                    return None
            return now

    def _now(self, pools: Sequence[str]) -> dict[str, int]:
        return {pool: self._counts[pool] for pool in pools}


WAKEUPS = InProcessWakeups()


class PgListener:
    """``LISTEN`` on the channels of some pools over a connection outside the pool.

    ``wait(timeout)`` returns True as soon as a notification arrives (and drains the
    ones queued behind it), False after ``timeout``. It also returns True right after a
    (re)connect: notifications sent while there was no listener are lost, so the caller
    should look for work at once. A broken connection is closed and reopened on the
    next call; the error goes to the caller, who then waits by polling.
    """

    def __init__(self, engine: Engine, pools: Sequence[str]) -> None:
        self._engine = engine
        self._channels = [channel(p) for p in pools]
        self._conn: Any = None

    def _connect(self) -> Any:
        from psycopg import pq, sql

        pooled = self._engine.raw_connection()
        conn = pooled.driver_connection
        if conn is None:
            pooled.close()
            raise RuntimeError("no driver connection")
        pooled.detach()  # ours from now on; never returned to the pool
        try:
            if conn.info.transaction_status != pq.TransactionStatus.IDLE:
                conn.rollback()
            conn.autocommit = True
            for name in self._channels:
                conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(name)))
        except BaseException:
            conn.close()
            raise
        log.info("Listening for new jobs on %s", ", ".join(self._channels))
        return conn

    def wait(self, timeout: float) -> bool:
        if self._conn is None:
            self._conn = self._connect()
            return True
        try:
            woken = self._received(timeout, stop_after=1) > 0
            if woken:
                # Drain what queued up behind it: one claim answers them all.
                self._received(_DRAIN_SECS)
            return woken
        except Exception:
            self.close()
            raise

    def _received(self, timeout: float, stop_after: int | None = None) -> int:
        """Notifications received within ``timeout``. Each generator holds the
        connection's lock until it is closed, so it is closed here explicitly."""
        gen = self._conn.notifies(timeout=timeout, stop_after=stop_after)
        try:
            return sum(1 for _ in gen)
        finally:
            gen.close()

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                log.debug("Closing the listener connection failed: %s", safe_error(exc))


def probe_delivery(engine: Engine, timeout: float = 3.0) -> bool:
    """Whether a notification sent from a pooled transaction reaches a listener on a
    connection of its own within ``timeout`` (``doctor``'s ``queue_listen``). Behind a
    transaction pooler it does not: LISTEN registers on whichever server connection ran it."""
    import secrets

    from psycopg import sql

    name = f"speech_doctor_{secrets.token_hex(6)}"
    pooled = engine.raw_connection()
    conn = pooled.driver_connection
    if conn is None:
        pooled.close()
        raise RuntimeError("no driver connection")
    pooled.detach()
    try:
        if not conn.autocommit:
            conn.rollback()
            conn.autocommit = True
        conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(name)))
        with engine.begin() as sender:
            sender.execute(select(func.pg_notify(name, "")))
        gen = conn.notifies(timeout=timeout, stop_after=1)
        try:
            return sum(1 for _ in gen) > 0
        finally:
            gen.close()
    finally:
        conn.close()
