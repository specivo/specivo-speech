"""Workers: the processes that claim jobs. Deployment-wide, no tenant."""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import Connection, delete, insert, select, update

from specivo_speech.store.repos._rows import all_rows, changed
from specivo_speech.store.rows import WorkerRow
from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.tables import workers
from specivo_speech.store.types import utc_after, utcnow

_COLUMNS = tuple(workers.c[f] for f in WorkerRow.__dataclass_fields__)

# "Leave unchanged" for ``update``'s optional values (None is a value: no current job).
UNCHANGED: Any = object()


@dataclass(frozen=True)
class NewWorker:
    id: uuid.UUID
    kind: str
    host: str
    version: str
    pool: str | None = None
    state: str = "starting"


@cross_tenant
def register(conn: Connection, worker: NewWorker) -> None:
    conn.execute(insert(workers).values(**asdict(worker)))


@cross_tenant
def update_state(
    conn: Connection,
    worker_id: uuid.UUID,
    *,
    state: str | Any = UNCHANGED,
    current_job_id: uuid.UUID | None | Any = UNCHANGED,
    models: list[str] | Any = UNCHANGED,
) -> bool:
    """Change what is given; always counts as a sign of life."""
    values: dict[str, Any] = {"heartbeat_at": utcnow()}
    for name, value in (("state", state), ("current_job_id", current_job_id), ("models", models)):
        if value is not UNCHANGED:
            values[name] = value
    return changed(conn.execute(update(workers).where(workers.c.id == worker_id).values(**values)))


@cross_tenant
def heartbeat(conn: Connection, worker_id: uuid.UUID) -> bool:
    return changed(conn.execute(update(workers).where(workers.c.id == worker_id).values(heartbeat_at=utcnow())))


@cross_tenant
def list_live(conn: Connection, max_age_secs: float) -> list[WorkerRow]:
    """Workers seen within ``max_age_secs`` that have not stopped, oldest first."""
    stmt = (
        select(*_COLUMNS)
        .where(workers.c.heartbeat_at > utc_after(-max_age_secs), workers.c.state != "stopped")
        .order_by(workers.c.started_at)
    )
    return all_rows(conn, stmt, WorkerRow)


@cross_tenant
def prune(conn: Connection, older_than_secs: float) -> int:
    """Delete the rows of workers that stopped, or were last seen, ``older_than_secs``
    ago (a killed worker never marks itself stopped). Returns how many."""
    # A running worker refreshes heartbeat_at every heartbeat (idle or busy), so the
    # age of the last sign of life covers both stopped and dead workers.
    stmt = delete(workers).where(workers.c.heartbeat_at < utc_after(-older_than_secs))
    return conn.execute(stmt).rowcount
