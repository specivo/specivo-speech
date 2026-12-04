"""Work in progress per tenant in this API process, with a limit: uploads, transcript
renders. The event loop is the only writer, so no lock is needed; a request over the
limit is refused at once (no queue), with the error the owner gives."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator, Callable

from specivo_speech.core.tenant import TenantContext


class TenantSlots:
    def __init__(self, refused: Callable[[], Exception]) -> None:
        self.active: dict[uuid.UUID, int] = {}
        self._refused = refused

    @contextlib.asynccontextmanager
    async def slot(self, tenant: TenantContext, limit: int) -> AsyncGenerator[None]:
        """One of the tenant's ``limit`` slots, else the owner's error."""
        count = self.active.get(tenant.tenant_id, 0)
        if count >= limit:
            raise self._refused()
        self.active[tenant.tenant_id] = count + 1
        try:
            yield
        finally:
            left = self.active[tenant.tenant_id] - 1
            if left:
                self.active[tenant.tenant_id] = left
            else:
                del self.active[tenant.tenant_id]
