"""A PostgreSQL session advisory lock, held by one process at a time across a deployment.

``SessionLock.try_hold()`` takes the lock on a connection of its own, outside the pool
and in autocommit mode (no transaction stays open while the lock is held), and keeps
it until ``release()`` or until the connection breaks. A holder that dies loses the
lock with its connection; another process gets it at its next try. Other dialects have
no such lock: there ``try_hold`` always succeeds (one process anyway).

Behind a transaction pooler (PgBouncer in transaction mode) a session lock is not
reliable: two processes may both believe they hold it. What it guards must stay safe
when it runs twice; it only saves the repeated work.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import Engine, func, select

log = logging.getLogger("store.locks")

# Lock keys of the service (the migration lock is 7211934001, in store.alembic.env).
BLOB_SWEEP_LOCK = 7211934002
# The housekeeper's retention sweep and tenant purges (added in 0.2.0).
RETENTION_LOCK = 7211934003


class SessionLock:
    def __init__(self, key: int, engine: Callable[[], Engine]) -> None:
        self.key = key
        self._engine = engine
        self._conn: Any = None

    @property
    def held(self) -> bool:
        return self._conn is not None

    def try_hold(self) -> bool:
        """True when this process holds the lock (now or still)."""
        engine = self._engine()
        if engine.dialect.name != "postgresql":
            return True
        if self._conn is not None:
            if self._alive():
                return True
            self.release()
        conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            got = bool(conn.execute(select(func.pg_try_advisory_lock(self.key))).scalar())
        except Exception:
            conn.close()
            raise
        if not got:
            conn.close()
            return False
        conn.detach()  # ours alone: a pooled connection would carry the lock to others
        self._conn = conn
        return True

    def _alive(self) -> bool:
        try:
            self._conn.execute(select(1))
            return True
        except Exception as exc:
            log.info("Lost the connection holding lock %d: %s", self.key, str(exc).strip()[:200])
            return False

    def release(self) -> None:
        """Give the lock up (closing the connection ends the session and the lock)."""
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.execute(select(func.pg_advisory_unlock(self.key)))
        except Exception:
            pass  # the connection is gone: so is the lock
        try:
            conn.close()
        except Exception as exc:
            log.debug("Closing the lock connection failed: %s", exc)
