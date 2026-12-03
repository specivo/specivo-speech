"""File claims, heartbeats, stale-claim recovery and retry scheduling.

A daemon takes a file by moving it out of ``pending`` in the same transaction as the
``FOR UPDATE SKIP LOCKED`` select, recording itself in ``claimed_by``. While it works
on the file a heartbeat thread keeps ``heartbeat_at`` fresh. A daemon that dies leaves
its file in a working status with a heartbeat that stops moving; the recovery sweep
(run at start and then periodically by every daemon) returns such files to ``pending``,
or marks them ``failed`` once their attempts are used up.

A failed attempt counts in ``retry_count``. A file gets ``1 + max_retries`` attempts in
all; a retry waits ``backoff_secs * 2**retry_count`` (capped) in ``next_attempt_at``.
"""

from __future__ import annotations

import logging
import os
import secrets
import socket
import threading
from dataclasses import dataclass

from specivo_speech.core.settings import load_daemon_settings
from specivo_speech.store.db import connect, transaction

log = logging.getLogger("daemon.claims")

WORKING_STATUSES = ("converting", "transcribing", "aligning", "diarizing")
_WORKING_SQL = "('converting', 'transcribing', 'aligning', 'diarizing')"


@dataclass(frozen=True)
class RecoveryConfig:
    heartbeat_secs: int = 30
    stale_secs: int = 300
    max_retries: int = 2
    backoff_secs: int = 60
    backoff_max_secs: int = 3600
    sweep_every_secs: int = 60

    @classmethod
    def from_env(cls) -> RecoveryConfig:
        s = load_daemon_settings()
        return cls(
            heartbeat_secs=s.claim_heartbeat_secs,
            stale_secs=s.stale_claim_secs,
            max_retries=s.max_file_retries,
            backoff_secs=s.retry_backoff_secs,
            backoff_max_secs=s.retry_backoff_max_secs,
        )

    def backoff_for(self, retry_count: int) -> int:
        """Seconds to wait before the attempt after ``retry_count`` earlier failures."""
        return min(self.backoff_max_secs, self.backoff_secs * (2 ** max(0, retry_count)))


def new_claimant() -> str:
    """``host:pid:token``. The token tells this process from an earlier one with the
    same host name and pid (a restarted container is host ``<id>``, pid 1 every time)."""
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"


# ---------------------------------------------------------------------------
# Claim
# ---------------------------------------------------------------------------

_CLAIM_UPDATE_SQL = """
UPDATE files
SET status = 'converting'::file_status,
    claimed_by = %s,
    heartbeat_at = NOW(),
    started_at = NOW(),
    next_attempt_at = NULL,
    updated_at = NOW()
WHERE id = %s
"""


# A file taken from a completed queue (added after the queue finished) reopens it.
_REOPEN_QUEUE_SQL = """
UPDATE queues
SET status = 'active'::queue_status, completed_at = NULL, updated_at = NOW()
WHERE id = %s AND status = 'completed'
"""


def claim_next(conn, next_file_sql: str, claimant: str) -> dict | None:
    """Select the next file and take it, in one transaction. Returns the row or None.

    Before this change the select's row lock ended at the next commit while the file
    was still ``pending``, so a second daemon could take the same file. When the file's
    queue was completed, it is reopened in the same transaction; the row then carries
    ``queue_reopened = True``.
    """
    with transaction(conn), conn.cursor() as cur:
        cur.execute(next_file_sql)
        row = cur.fetchone()
        if row is not None:
            cur.execute(_CLAIM_UPDATE_SQL, (claimant, row["id"]))
            cur.execute(_REOPEN_QUEUE_SQL, (row["queue_id"],))
            reopened = cur.rowcount == 1
    if row is None:
        return None
    return {**dict(row), "queue_reopened": reopened}


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------

_HEARTBEAT_SQL = (
    """
UPDATE files SET heartbeat_at = NOW()
WHERE id = %s AND claimed_by = %s AND status IN """
    + _WORKING_SQL
)


class Heartbeat:
    """Keep ``heartbeat_at`` of one claimed file fresh from a background thread.

    Uses its own connection (the worker's connection is busy and not thread-safe).
    Errors are logged and retried on the next beat; they never reach the worker.
    """

    def __init__(self, conn_factory, file_id: str, claimant: str, interval: float) -> None:
        self._conn_factory = conn_factory
        self._file_id = file_id
        self._claimant = claimant
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{file_id[:8]}", daemon=True)
        self._conn = None
        self.beats = 0
        self.lost = False

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=10)

    def _run(self) -> None:
        try:
            while not self._stop.wait(self._interval):
                self._beat()
        finally:
            self._close()

    def _beat(self) -> None:
        try:
            if self._conn is None or self._conn.closed:
                self._conn = connect(self._conn_factory)
            with self._conn.cursor() as cur:
                cur.execute(_HEARTBEAT_SQL, (self._file_id, self._claimant))
                updated = cur.rowcount
            self._conn.commit()
            self.beats += 1
            if updated == 0 and not self.lost:
                self.lost = True
                log.warning(
                    "Claim on file %s is no longer ours (recovered by another daemon after a stall?)", self._file_id
                )
        except Exception as exc:
            log.warning("Heartbeat for file %s failed: %s", self._file_id, exc)
            self._close()

    def _close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


# ---------------------------------------------------------------------------
# Recovery sweep
# ---------------------------------------------------------------------------

# Files in a working status whose daemon stopped beating. COALESCE covers rows from
# before migration 008 (no heartbeat): their last status change stands in for it.
# Locked rows are skipped, so several daemons may sweep at once.
_STALE_SELECT = (
    """
SELECT id, claimed_by FROM files
WHERE status IN """
    + _WORKING_SQL
    + """
  AND COALESCE(heartbeat_at, updated_at) < NOW() - make_interval(secs => %s)
FOR UPDATE SKIP LOCKED
"""
)

_BY_ID_SELECT = (
    """
SELECT id, claimed_by FROM files
WHERE status IN """
    + _WORKING_SQL
    + """
  AND id = ANY(%s::uuid[])
FOR UPDATE SKIP LOCKED
"""
)

_RECOVER_UPDATE = """
WITH victims AS ({select})
UPDATE files f SET
    status = (CASE WHEN f.retry_count + 1 <= %s THEN 'pending' ELSE 'failed' END)::file_status,
    next_attempt_at = CASE WHEN f.retry_count + 1 <= %s THEN NOW() ELSE NULL END,
    retry_count = f.retry_count + 1,
    error_message = 'interrupted: the daemon working on this file stopped (' || f.status || ')',
    claimed_by = NULL,
    heartbeat_at = NULL,
    updated_at = NOW()
FROM victims v
WHERE f.id = v.id
RETURNING f.id, f.queue_id, f.status, f.retry_count, v.claimed_by AS previous_claimant
"""


def _recover(conn, select_sql: str, select_args: tuple, max_retries: int) -> list[dict]:
    with transaction(conn), conn.cursor() as cur:
        cur.execute(_RECOVER_UPDATE.format(select=select_sql), (*select_args, max_retries, max_retries))
        rows = [dict(r) for r in cur.fetchall()]
    return rows


def recover_stale(conn, stale_secs: int, max_retries: int) -> list[dict]:
    """Return stale working files to ``pending`` (or ``failed``). Returns the rows changed."""
    return _recover(conn, _STALE_SELECT, (stale_secs,), max_retries)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def recover_own_host(conn, claimant: str, max_retries: int) -> list[dict]:
    """At start: recover at once the files an earlier process on this host left behind.

    A claim with this host name whose pid is ours (a restarted container: same host
    name, pid 1 again, different token) or whose pid no longer runs cannot be alive,
    so there is no need to wait for its heartbeat to go stale.
    """
    host, pid, _ = claimant.split(":", 2)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, claimed_by FROM files WHERE status IN "
            + _WORKING_SQL
            + " AND claimed_by LIKE %s AND claimed_by <> %s",
            (host.replace("%", r"\%").replace("_", r"\_") + ":%", claimant),
        )
        rows = cur.fetchall()
    conn.commit()
    dead = []
    for row in rows:
        parts = (row["claimed_by"] or "").split(":")
        if len(parts) < 2 or parts[0] != host or not parts[1].isdigit():
            continue
        other_pid = int(parts[1])
        if other_pid == int(pid) or not _pid_alive(other_pid):
            dead.append(str(row["id"]))
    if not dead:
        return []
    return _recover(conn, _BY_ID_SELECT, (dead,), max_retries)


# ---------------------------------------------------------------------------
# Failure of an attempt
# ---------------------------------------------------------------------------


def record_failure(conn, file_id: str, error: str, retryable: bool, config: RecoveryConfig) -> dict:
    """Mark a failed attempt: back to ``pending`` with a delay, or ``failed`` for good.

    Returns ``{"status", "retry_count", "delay_secs"}``.
    """
    with transaction(conn), conn.cursor() as cur:
        # one transaction: read the count under a row lock, then write
        cur.execute("SELECT retry_count FROM files WHERE id = %s FOR UPDATE", (file_id,))
        row = cur.fetchone()
        previous = (row["retry_count"] if row else 0) or 0
        count = previous + 1
        if retryable and count <= config.max_retries:
            delay = config.backoff_for(previous)
            cur.execute(
                """
                UPDATE files SET status = 'pending'::file_status, retry_count = %s,
                    error_message = %s, next_attempt_at = NOW() + make_interval(secs => %s),
                    claimed_by = NULL, heartbeat_at = NULL, updated_at = NOW()
                WHERE id = %s
                """,
                (count, error, delay, file_id),
            )
            result = {"status": "pending", "retry_count": count, "delay_secs": delay}
        else:
            cur.execute(
                """
                UPDATE files SET status = 'failed'::file_status, retry_count = %s,
                    error_message = %s, next_attempt_at = NULL,
                    claimed_by = NULL, heartbeat_at = NULL, updated_at = NOW()
                WHERE id = %s
                """,
                (count, error, file_id),
            )
            result = {"status": "failed", "retry_count": count, "delay_secs": None}
    return result


def is_retryable(exc: BaseException) -> bool:
    from specivo_speech.core.errors import PermanentFileError
    from specivo_speech.registry import model_registry as reg

    return not isinstance(exc, (PermanentFileError, reg.ComboError))
