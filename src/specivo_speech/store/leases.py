"""Run leases: one process of a deployment at a time does a periodic run.

``RunLease(name, ttl_secs, holder)`` is a row of ``service_leases``. ``try_take()`` takes
it in one statement on the database's clock when it is free, expired or already ours;
``release()`` lets it expire at once. Nothing is held between those statements: no
session, no open transaction, no connection of its own. So a lease holds the same way on
a direct connection and through a pooler in session or transaction mode (a session
advisory lock does not: behind a transaction pooler it lands on a server connection that
other clients get next).

A holder that dies keeps the lease until it expires. Its TTL is the run's own time limit
plus ``MARGIN_SECS``: the runs stop at their limit between items, so no renewal is needed.
A store call that hangs past the TTL lets a second process start a run: what a lease
guards must stay safe when it runs twice (the sweeps are idempotent). The lease only saves
the repeated work.
"""

from __future__ import annotations

import logging
import uuid

from specivo_speech.core.error_text import safe_error
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import leases

log = logging.getLogger("store.leases")

# The lease names of the service.
BLOB_SWEEP = "blob_sweep"
RETENTION_SWEEP = "retention_sweep"
# Added to the run's time limit: the TTL of its lease.
MARGIN_SECS = 60.0


def default_holder() -> str:
    """A holder name unique to this lease object (the housekeeper passes its worker id)."""
    return str(uuid.uuid4())


class RunLease:
    def __init__(self, name: str, ttl_secs: float, holder: str | None = None) -> None:
        self.name = name
        self.ttl_secs = ttl_secs
        self.holder = holder or default_holder()
        self.held = False

    @classmethod
    def for_run(cls, name: str, run_max_secs: float, holder: str | None = None) -> RunLease:
        """A lease that outlives a run limited to ``run_max_secs`` by ``MARGIN_SECS``."""
        return cls(name, run_max_secs + MARGIN_SECS, holder)

    def try_take(self) -> bool:
        """True when this process holds the lease now (taken or renewed)."""
        with begin() as conn:
            self.held = leases.take(conn, self.name, self.holder, self.ttl_secs)
        return self.held

    def release(self) -> None:
        """Let the lease expire now (if it is still ours). A failure is logged: the lease
        then expires on its own."""
        if not self.held:
            return
        self.held = False
        try:
            with begin() as conn:
                leases.release(conn, self.name, self.holder)
        except Exception as exc:
            log.warning("Could not release the lease %s: %s", self.name, safe_error(exc))
