"""Fetches by URL: one row per file created from a URL, the housekeeper's work item. Added in 0.4.0.

A fetch is ``pending`` until an attempt stores the body (``succeeded``) or fails for good
(``failed``); either way its sealed URL is cleared. Like a webhook delivery an attempt holds
a lease: the claim sets ``lease_token`` and ``lease_expires_at`` and moves
``next_attempt_at`` to the end of the lease, so a fetch whose housekeeper died is due again
when the lease runs out; every outcome is written only by the lease's holder. The claim
counts the attempt (``attempts``), so one whose housekeeper died or was stopped counts too;
a fetch due again with all its attempts used is closed (``close_spent``), never claimed.
``lease_expires_at`` has no index (the store's rule for lease columns).

The file is ``pending`` while its fetch is; the fetch's end sets the file ``ready`` or
``failed`` in the same transaction (``store.repos.files``). A fetch whose file stopped being
pending (deleted, expired, its tenant purged) is closed by the claim instead of being run.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, and_, case, func, insert, or_, select, update

from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, changed, identity
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import files, tenants, url_fetches
from specivo_speech.store.types import utc_after, utcnow

_F = url_fetches
_PENDING = "pending"
# What a fetch whose file is no longer pending ends with.
FILE_GONE = "file_gone"
# What the retention sweep ends a fetch pending too long with.
EXPIRED = "expired"
# What a fetch ends with whose last attempt never reported (its housekeeper died or was stopped).
INTERRUPTED = "interrupted"


@dataclass(frozen=True, slots=True)
class FetchState:
    """What the file resource shows of a fetch."""

    id: uuid.UUID
    host: str
    status: str
    attempts: int
    last_error: str | None
    last_status_code: int | None


_STATE = (_F.c.id, _F.c.host, _F.c.status, _F.c.attempts, _F.c.last_error, _F.c.last_status_code)


@tenant_scoped
def add(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, sealed_url: str, host: str) -> FetchState:
    """The fetch of a new ``pending`` file (insert it in the file's transaction)."""
    stmt = (
        insert(_F)
        .values(**identity(file_id), tenant_id=tenant.tenant_id, sealed_url=sealed_url, host=host)
        .returning(*_STATE)
    )
    return FetchState(**conn.execute(stmt).mappings().one())


@tenant_scoped
def states(conn: Connection, tenant: TenantContext, file_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, FetchState]:
    """The fetches of these files, by file id (files not fetched are absent)."""
    if not file_ids:
        return {}
    stmt = select(*_STATE).where(_F.c.tenant_id == tenant.tenant_id, _F.c.id.in_(list(file_ids)))
    return {row.id: row for row in all_rows(conn, stmt, FetchState)}


@dataclass(frozen=True, slots=True)
class Claimed:
    id: uuid.UUID  # the file's id
    tenant_id: uuid.UUID
    sealed_url: str
    host: str
    attempt: int  # this attempt's number, from 1
    tenant_policy: dict[str, Any]
    tenant_quotas: dict[str, Any]
    lease_token: uuid.UUID


def _closed(error: str) -> dict[str, Any]:
    return {
        "status": "failed",
        "sealed_url": None,
        "last_error": error,
        "lease_token": None,
        "lease_expires_at": None,
        "finished_at": utcnow(),
        "updated_at": utcnow(),
    }


def _close_orphans(conn: Connection, ids: list[uuid.UUID]) -> None:
    conn.execute(update(_F).where(_F.c.id.in_(ids), _F.c.status == _PENDING).values(**_closed(FILE_GONE)))


@tenant_scoped
def close_for_files(conn: Connection, tenant: TenantContext, file_ids: Collection[uuid.UUID]) -> int:
    """Close the pending fetches of files being deleted (in the deletion's transaction):
    ``failed``, ``file_gone``, the sealed URL cleared at once. An attempt in flight then
    finds its fetch closed and removes what it stored."""
    if not file_ids:
        return 0
    stmt = (
        update(_F)
        .where(_F.c.tenant_id == tenant.tenant_id, _F.c.id.in_(list(file_ids)), _F.c.status == _PENDING)
        .values(**_closed(FILE_GONE))
    )
    return conn.execute(stmt).rowcount or 0


@cross_tenant
def close_stale(conn: Connection, max_age_secs: float, batch: int) -> int:
    """The retention sweep's backstop: fail up to ``batch`` fetches still pending
    ``max_age_secs`` after their file was created (none running: no live lease), clear
    their URLs and fail their files. Also when the fetch loop is off. Rows another
    transaction holds (file or fetch) are skipped."""
    due = (
        select(_F.c.id)
        .join(files, and_(files.c.tenant_id == _F.c.tenant_id, files.c.id == _F.c.id))
        .where(
            _F.c.status == _PENDING,
            _F.c.created_at < utc_after(-max_age_secs),
            or_(_F.c.lease_expires_at.is_(None), _F.c.lease_expires_at < utcnow()),
        )
        .order_by(_F.c.created_at)
        .limit(batch)
        .with_for_update(of=(files.c.id, _F.c.id), skip_locked=True)
    )
    ids = list(conn.execute(due).scalars())
    if not ids:
        return 0
    conn.execute(update(_F).where(_F.c.id.in_(ids)).values(**_closed(EXPIRED)))
    conn.execute(update(files).where(files.c.id.in_(ids), files.c.status == _PENDING).values(status="failed"))
    return len(ids)


@dataclass(frozen=True, slots=True)
class Spent:
    """A fetch closed because it was due with all its attempts used."""

    id: uuid.UUID
    attempts: int
    last_error: str


@cross_tenant
def close_spent(conn: Connection, max_attempts: int, batch: int) -> list[Spent]:
    """Fail up to ``batch`` due fetches that have had ``max_attempts`` attempts, with their
    files, and clear their URLs: the last attempt never reported (``interrupted``), or the
    limit was lowered meanwhile (its last error stays). Rows another transaction holds (file
    or fetch) are skipped."""
    due = (
        select(_F.c.id)
        .join(files, and_(files.c.tenant_id == _F.c.tenant_id, files.c.id == _F.c.id))
        .where(
            _F.c.status == _PENDING,
            _F.c.next_attempt_at <= utcnow(),
            _F.c.attempts >= max_attempts,
            files.c.status == _PENDING,
        )
        .order_by(_F.c.next_attempt_at, _F.c.id)
        .limit(batch)
        .with_for_update(of=(files.c.id, _F.c.id), skip_locked=True)
    )
    ids = list(conn.execute(due).scalars())
    if not ids:
        return []
    reported = _F.c.lease_token.is_(None)
    values = {
        **_closed(INTERRUPTED),
        "last_error": case((reported, func.coalesce(_F.c.last_error, INTERRUPTED)), else_=INTERRUPTED),
        "last_status_code": case((reported, _F.c.last_status_code), else_=None),
    }
    stmt = update(_F).where(_F.c.id.in_(ids)).values(**values).returning(_F.c.id, _F.c.attempts, _F.c.last_error)
    closed = all_rows(conn, stmt, Spent)
    conn.execute(
        update(files)
        .where(files.c.id.in_(ids), files.c.status == _PENDING)
        .values(status="failed", updated_at=utcnow())
    )
    return closed


@cross_tenant
def claim_due(conn: Connection, batch: int, lease_secs: float, max_attempts: int) -> list[Claimed]:
    """Claim up to ``batch`` due fetches of every tenant (oldest due first, skipping rows
    another housekeeper holds) and count the attempt. Due fetches whose file is no longer
    ``pending`` are closed (``failed``, ``file_gone``, the URL cleared) instead; those with
    ``max_attempts`` attempts are left to ``close_spent``. ``batch`` 0 claims nothing."""
    if batch <= 0:
        return []
    due = (
        select(_F.c.id, files.c.status.label("file_status"))
        .join(files, and_(files.c.tenant_id == _F.c.tenant_id, files.c.id == _F.c.id))
        .where(
            _F.c.status == _PENDING,
            _F.c.next_attempt_at <= utcnow(),
            or_(_F.c.attempts < max_attempts, files.c.status != _PENDING),
        )
        .order_by(_F.c.next_attempt_at, _F.c.id)
        .limit(batch)
        .with_for_update(of=_F, skip_locked=True)
    )
    rows = conn.execute(due).all()
    orphans = [r.id for r in rows if r.file_status != _PENDING]
    if orphans:
        _close_orphans(conn, orphans)
    chosen = [r.id for r in rows if r.file_status == _PENDING]
    if not chosen:
        return []
    token = new_id()
    conn.execute(
        update(_F)
        .where(_F.c.id.in_(chosen))
        .values(
            attempts=_F.c.attempts + 1,
            lease_token=token,
            lease_expires_at=utc_after(lease_secs),
            next_attempt_at=utc_after(lease_secs),
            updated_at=utcnow(),
        )
    )
    stmt = (
        select(
            _F.c.id,
            _F.c.tenant_id,
            _F.c.sealed_url,
            _F.c.host,
            _F.c.attempts.label("attempt"),
            tenants.c.policy.label("tenant_policy"),
            tenants.c.quotas.label("tenant_quotas"),
        )
        .join(tenants, tenants.c.id == _F.c.tenant_id)
        .where(_F.c.id.in_(chosen))
        .order_by(_F.c.id)
    )
    return [Claimed(lease_token=token, **row) for row in conn.execute(stmt).mappings().all()]


@dataclass(frozen=True, slots=True)
class Outcome:
    """One attempt's result. ``error`` None: stored. ``retry_in``: seconds to the next attempt
    after a failure; None after a failure ends the fetch ``failed``."""

    error: str | None = None
    status_code: int | None = None
    retry_in: float | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def final(self) -> bool:
        return self.ok or self.retry_in is None


# What ``lease_state`` finds of an attempt's fetch.
HELD = "held"  # pending, this attempt's lease: it may record its outcome
LOST = "lost"  # pending under another lease (this one ran out): another attempt records
SUCCEEDED = "succeeded"  # another attempt stored the content
CLOSED = "closed"  # failed meanwhile: the file deleted, the fetch expired or failed
GONE = "gone"  # no row: the file was purged with its tenant


@tenant_scoped
def lease_state(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, lease_token: uuid.UUID) -> str:
    """Lock the file and its fetch (in that order, as a deletion does) and say whether this
    attempt still holds the fetch (``HELD``) or what became of it."""
    conn.execute(
        select(files.c.id).where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id).with_for_update()
    )
    row = conn.execute(
        select(_F.c.status, _F.c.lease_token)
        .where(_F.c.tenant_id == tenant.tenant_id, _F.c.id == file_id)
        .with_for_update()
    ).one_or_none()
    if row is None:
        return GONE
    if row.status == _PENDING:
        return HELD if row.lease_token == lease_token else LOST
    return SUCCEEDED if row.status == "succeeded" else CLOSED


@tenant_scoped
def finish(
    conn: Connection, tenant: TenantContext, file_id: uuid.UUID, *, lease_token: uuid.UUID, outcome: Outcome
) -> bool:
    """Record an attempt's outcome (the claim counted it); False when the lease was lost
    (another housekeeper took it)."""
    values: dict[str, object] = {
        "lease_token": None,
        "lease_expires_at": None,
        "last_error": outcome.error,
        "last_status_code": outcome.status_code,
        "updated_at": utcnow(),
    }
    if outcome.final:
        values |= {"status": "succeeded" if outcome.ok else "failed", "sealed_url": None, "finished_at": utcnow()}
    else:
        values["next_attempt_at"] = utc_after(outcome.retry_in or 0)
    stmt = (
        update(_F)
        .where(
            _F.c.tenant_id == tenant.tenant_id,
            _F.c.id == file_id,
            _F.c.lease_token == lease_token,
            _F.c.status == _PENDING,
        )
        .values(**values)
    )
    return changed(conn.execute(stmt))
