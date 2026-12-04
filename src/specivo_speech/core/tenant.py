"""The tenant a piece of work belongs to.

Every repository function on tenant data takes a ``TenantContext`` as its second
argument. It is a type of its own, so a bare UUID (a file id, a job id) can never be
passed where a tenant is meant. It is made in a few places only: the key check (from
the key's row), a worker (from the job it claimed), the command line and admin paths
(an explicit tenant), and tests.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TenantContext:
    tenant_id: uuid.UUID

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, uuid.UUID):
            raise TypeError(f"tenant_id must be a uuid.UUID, not {type(self.tenant_id).__name__}")
