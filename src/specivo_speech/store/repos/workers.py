"""Workers: the processes that claim jobs. Deployment-wide, no tenant."""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import Connection, case, delete, insert, literal, select, update

from specivo_speech.core.pools import MEDIA
from specivo_speech.store.repos._rows import all_rows, changed
from specivo_speech.store.rows import WorkerRow, pool_names
from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.tables import workers
from specivo_speech.store.types import utc_after, utcnow

# A worker counts as live when it was heard from within this many seconds (an idle
# worker beats every JOB_HEARTBEAT_SECS, 30 by default).
LIVE_WORKER_SECS = 300.0

_COLUMNS = tuple(workers.c[f] for f in WorkerRow.__dataclass_fields__)


@dataclass(frozen=True)
class NewWorker:
    id: uuid.UUID
    kind: str
    host: str
    version: str
    pool: str | None = None
    state: str = "starting"
    # [{"device": "cpu", "compute_type": "int8"}, ...]
    devices: list[dict[str, Any]] = field(default_factory=list)
    # Catalogue ids this worker can load.
    installed: list[str] = field(default_factory=list)
    # What its ffmpeg has for the presets (a media worker; ``core.conversions``); None: not checked.
    encoders: list[str] | None = None


@cross_tenant
def register(conn: Connection, worker: NewWorker) -> None:
    conn.execute(insert(workers).values(**asdict(worker)))


# What a worker reports about itself (any subset, by keyword).
_STATE_FIELDS = frozenset({"state", "current_job_id", "models", "installed"})


@cross_tenant
def update_state(conn: Connection, worker_id: uuid.UUID, **changes: Any) -> bool:
    """Change what is given (``state``, ``current_job_id``, ``models``, ``installed``);
    always counts as a sign of life."""
    unknown = set(changes) - _STATE_FIELDS
    if unknown:
        raise TypeError(f"not a worker state field: {', '.join(sorted(unknown))}")
    values: dict[str, Any] = {"heartbeat_at": utcnow(), **changes}
    return changed(conn.execute(update(workers).where(workers.c.id == worker_id).values(**values)))


@cross_tenant
def heartbeat(conn: Connection, worker_id: uuid.UUID) -> bool:
    return changed(conn.execute(update(workers).where(workers.c.id == worker_id).values(heartbeat_at=utcnow())))


@cross_tenant
def mark_all_stopped(conn: Connection) -> int:
    """Every row of an earlier process (``queue.recovery.take_over``); how many."""
    stmt = update(workers).where(workers.c.state != "stopped").values(state="stopped", current_job_id=None, models=[])
    return conn.execute(stmt).rowcount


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
def installed_models(conn: Connection, max_age_secs: float) -> list[tuple[str, list[str]]]:
    """``(pool, installed ids)`` of the live inference workers (seen within
    ``max_age_secs``, not stopped): what the planner may route to."""
    stmt = select(workers.c.pool, workers.c.installed).where(
        workers.c.heartbeat_at > utc_after(-max_age_secs),
        workers.c.state.notin_(("stopped", "error")),
        workers.c.kind == "inference",
    )
    return [(row.pool or "", list(row.installed or [])) for row in conn.execute(stmt)]


@cross_tenant
def last_installed(conn: Connection, pool: str) -> list[str] | None:
    """What the last worker of the inference pool ``pool`` had installed, whatever became of
    it; None when the pool never had one (or its rows are gone). A worker of this inference
    pool alone counts before one that serves others too (it may only have helped out with other
    models). Added in 0.4.0."""
    listed = (literal(",") + workers.c.pool + literal(",")).contains(f",{pool},", autoescape=True)
    stmt = (
        select(workers.c.installed)
        .where(workers.c.kind == "inference", listed)
        .order_by(
            case((workers.c.pool.in_((pool, f"{pool},{MEDIA}", f"{MEDIA},{pool}")), 0), else_=1),
            workers.c.heartbeat_at.desc(),
            workers.c.id.desc(),
        )
        .limit(1)
    )
    row = conn.execute(stmt).one_or_none()
    return list(row.installed or []) if row is not None else None


@cross_tenant
def media_encoders(conn: Connection, max_age_secs: float) -> list[list[str] | None]:
    """The ``encoders`` lists of the live workers that claim the ``media`` pool (seen
    within ``max_age_secs``, not stopped or failed); None for one that did not check."""
    stmt = select(workers.c.pool, workers.c.encoders).where(
        workers.c.heartbeat_at > utc_after(-max_age_secs),
        workers.c.state.notin_(("stopped", "error")),
        workers.c.kind.in_(("inference", "media")),
    )
    return [
        list(row.encoders) if isinstance(row.encoders, list) else None
        for row in conn.execute(stmt)
        if "media" in pool_names(row.pool)
    ]


@cross_tenant
def prune(conn: Connection, older_than_secs: float) -> int:
    """Delete the rows of workers that stopped, or were last seen, ``older_than_secs``
    ago (a killed worker never marks itself stopped), except the one of each inference pool
    that ``last_installed`` reads: it holds the models of a pool without a live worker.
    Returns how many."""
    # A running worker refreshes heartbeat_at every heartbeat (idle or busy), so the
    # age of the last sign of life covers both stopped and dead workers.
    stmt = delete(workers).where(
        workers.c.heartbeat_at < utc_after(-older_than_secs), workers.c.id.not_in(_last_of_each_pool(conn))
    )
    return conn.execute(stmt).rowcount


def _last_of_each_pool(conn: Connection) -> list[uuid.UUID]:
    """The ids of the rows ``last_installed`` reads, over every inference pool."""
    stmt = (
        select(workers.c.id, workers.c.pool)
        .where(workers.c.kind == "inference")
        .order_by(workers.c.heartbeat_at.desc(), workers.c.id.desc())
    )
    alone: dict[str, uuid.UUID] = {}
    shared: dict[str, uuid.UUID] = {}
    for row in conn.execute(stmt):  # the newest first
        names = [name for name in pool_names(row.pool) if name != MEDIA]
        for name in names:
            (alone if len(names) == 1 else shared).setdefault(name, row.id)
    return list({**shared, **alone}.values())
