"""``file.expiring`` webhook events: notice before retention deletes a file (added in 0.3.0).

A step of the retention sweep. Only tenants with an enabled endpoint that receives
``file.expiring`` are looked at (subscribing is the opt-in). For each, its live files
that expire within ``WEBHOOK_FILE_EXPIRING_HOURS`` and have no notice for that expiry
yet get one event each, ``{"file": {"id", "expires_at"}}``, written in the transaction
that records the notice (``files.expiry_notice_for``). An expiry that moves later (an
upload kept after use) gets a new notice before the new time; a notice may so come for a
file the sweep then keeps a while longer.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from specivo_speech.core.tenant import TenantContext
from specivo_speech.core.timestamps import iso_millis
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, outbox, webhook_endpoints
from specivo_speech.webhooks import events

log = logging.getLogger("housekeeper.notices")


def _notify_tenant(tenant: TenantContext, within_secs: float, batch: int) -> int:
    with begin(tenant) as conn:
        due = files.expiring(conn, tenant, within_secs, batch)
        for file in due:
            data = {"file": {"id": str(file.id), "expires_at": iso_millis(file.expires_at)}}
            outbox.write(conn, tenant, outbox.NewEvent(events.FILE_EXPIRING, file.id, data))
            files.mark_expiry_noticed(conn, tenant, file.id, file.expires_at)
    return len(due)


def notify_expiring(within_secs: float, batch: int, spent: Callable[[], bool]) -> tuple[int, int]:
    """One pass: (events written, tenants that failed). ``within_secs`` 0: nothing."""
    if within_secs <= 0:
        return 0, 0
    with begin() as conn:
        tenant_ids = webhook_endpoints.tenants_receiving(conn, events.FILE_EXPIRING)
    written = failed = 0
    for tenant_id in tenant_ids:
        while not spent():
            try:
                made = _notify_tenant(TenantContext(tenant_id), within_secs, batch)
            except Exception as exc:
                failed += 1
                log.warning("Expiry notices of tenant %s: %s", tenant_id, type(exc).__name__)
                break
            written += made
            if made < batch:
                break
    return written, failed
