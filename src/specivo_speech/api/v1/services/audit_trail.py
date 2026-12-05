"""Audit rows of API changes: the acting key, the client's address and the request id
come from the request's context (``core.actor``, ``core.logs``)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Connection

from specivo_speech.core import actor, logs
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import audit


def record(
    conn: Connection,
    action: audit.Action,
    tenant: TenantContext | None,
    target: tuple[str, Any] | None = None,
    /,
    **details: Any,
) -> None:
    """Write an audit row for ``action`` in the caller's transaction."""
    who = actor.current()
    kind, target_id = (target[0], str(target[1])) if target is not None else (None, None)
    audit.record(
        conn,
        audit.AuditEntry(
            action,
            "key" if who is not None else "system",
            tenant_id=tenant.tenant_id if tenant is not None else None,
            actor_key_id=who.key_id if who is not None else None,
            target_kind=kind,
            target_id=target_id,
            ip=who.ip if who is not None else None,
            request_id=logs.request_id(),
            details={k: v for k, v in details.items() if v is not None},
        ),
    )
