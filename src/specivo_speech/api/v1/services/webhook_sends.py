"""The limit of webhook `test` and `redeliver` (``WEBHOOK_SENDS_PER_MINUTE``). Added in 0.4.0.

Both make the deployment call a receiver now. A tenant's calls together draw from one bucket
in the database (``store.repos.webhook_sends``), whichever API process answers them. The send
is taken in the transaction that queues the delivery: an answer without a delivery (404, 409
and any failure) takes none. The bucket shows as ``webhook_sends`` in the ``RateLimit``
headers of every answer, next to the key's and the tenant's own.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy import Connection

from specivo_speech.api import rate_limit
from specivo_speech.api.v1.errors import rate_limited
from specivo_speech.api.v1.settings import ApiSettings
from specivo_speech.core import metrics
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import webhook_sends
from specivo_speech.store.repos.webhook_sends import Bucket


class SendLimit:
    """The limit for one request (``per_minute`` 0: none)."""

    def __init__(self, request: Request, per_minute: int) -> None:
        self._state = request.state
        self._others: dict[str, str] | None = None
        self._per_minute = per_minute

    async def send[T](self, tenant: TenantContext, queue: Callable[..., T], *args: Any) -> T:
        """Run ``queue(conn, tenant, *args)``, which adds one delivery, within the limit: 429
        ``rate_limited`` without a send left, before ``queue`` looks anything up."""
        # The headers of the limits the key check applied (``api.v1.security``).
        self._others = getattr(self._state, "rate_limit_headers", None)
        async with abegin(tenant) as conn:
            if self._per_minute <= 0:
                return await conn.run_sync(queue, tenant, *args)
            before = await conn.run_sync(self._take, tenant)
            made = await conn.run_sync(queue, tenant, *args)
        self._show(before.after_one())
        return made

    def _take(self, conn: Connection, tenant: TenantContext) -> Bucket:
        bucket = webhook_sends.take(conn, tenant, self._per_minute)
        self._show(bucket)  # as it stays if the transaction rolls back
        if not bucket.left:
            metrics.RATE_LIMIT_REFUSALS.labels(rate_limit.WEBHOOK_SENDS).inc()
            raise rate_limited(bucket.wait_secs)
        return bucket

    def _show(self, bucket: Bucket) -> None:
        shown = rate_limit.bucket_headers(
            rate_limit.WEBHOOK_SENDS, bucket.per_minute, left=bucket.left, full_in_secs=bucket.full_in_secs
        )
        self._state.rate_limit_headers = rate_limit.merge_headers(self._others, shown)


def _send_limit(request: Request, settings: ApiSettings) -> SendLimit:
    return SendLimit(request, settings.webhook_sends_per_minute)


Sends = Annotated[SendLimit, Depends(_send_limit)]
