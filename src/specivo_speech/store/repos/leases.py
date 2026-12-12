"""Run leases (``service_leases``): deployment-wide, no tenant. See ``store.leases``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, or_, select, update

from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.tables import service_leases
from specivo_speech.store.types import utc_after, utcnow


@dataclass(frozen=True)
class Lease:
    name: str
    holder: str
    acquired_at: datetime
    expires_at: datetime


def _insert(conn: Connection) -> Any:
    """The dialect's INSERT, which has ``on_conflict_do_update`` (PostgreSQL; SQLite 3.24+)."""
    if conn.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    return insert


@cross_tenant
def take(conn: Connection, name: str, holder: str, ttl_secs: float) -> bool:
    """Take lease ``name`` for ``ttl_secs`` when it is free, expired or already ``holder``'s
    (then it is renewed). One statement on the database's clock: True when it is ours."""
    t = service_leases
    values = {"holder": holder, "acquired_at": utcnow(), "expires_at": utc_after(ttl_secs)}
    stmt = (
        _insert(conn)(t)
        .values(name=name, **values)
        .on_conflict_do_update(
            index_elements=[t.c.name],
            set_=values,
            where=or_(t.c.expires_at < utcnow(), t.c.holder == holder),
        )
        .returning(t.c.holder)
    )
    return conn.execute(stmt).first() is not None


@cross_tenant
def release(conn: Connection, name: str, holder: str) -> bool:
    """Give lease ``name`` up if ``holder`` holds it; False otherwise. It expires at once,
    marked as given back: ``expires_at = acquired_at`` (a lease that merely ran out keeps
    its later ``expires_at``, which ``doctor`` reports)."""
    t = service_leases
    stmt = update(t).where(t.c.name == name, t.c.holder == holder).values(expires_at=t.c.acquired_at)
    return conn.execute(stmt).rowcount > 0


@cross_tenant
def all_leases(conn: Connection) -> list[Lease]:
    t = service_leases
    rows = conn.execute(select(t.c.name, t.c.holder, t.c.acquired_at, t.c.expires_at).order_by(t.c.name))
    return [Lease(*row) for row in rows]
