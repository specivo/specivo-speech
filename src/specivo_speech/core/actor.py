"""Who makes the current API request, for the audit log: the key's id and the client's
address, set by the key check (``api.v1.security``) for the rest of the request (a
context variable, so a task or thread of another request never sees it)."""

from __future__ import annotations

import contextvars
import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class Actor:
    key_id: uuid.UUID
    ip: str | None


_actor: contextvars.ContextVar[Actor | None] = contextvars.ContextVar("speech_actor", default=None)


def set_actor(actor: Actor | None) -> None:
    _actor.set(actor)


def current() -> Actor | None:
    return _actor.get()
