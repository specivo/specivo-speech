"""``recognize_seconds_per_day``: the calls in flight count too. Added in 0.4.0.

``reserve`` runs once the length of a call is known and before its model runs, in one short
transaction: the tenant's reservations wait for each other (``recognize_calls.lock``), the
day's recorded audio and every call in flight are summed once, whichever realtime process
has them, and the call's audio is added as a row of ``recognize_calls`` when it fits. So the
quota is never passed, and as many calls get in as fit. A tenant without the quota costs no
query.

A refused call gets one of two answers:

- the **recorded** audio leaves no room for it: 429 until the next UTC day;
- only the calls in flight do: 429 for about a deadline, by when they are recorded or gone.

The usage record of the call replaces its row in one transaction (``usage.record``); a call
that ends without a record gives it back (``usage.AbandonedRows.release``). When the process
is killed the row stops counting after the call's deadline plus ``GRACE_SECS``.

A reservation waits at most ``MAX_WAIT_SECS`` for the others of its tenant, and never more
than half of the time its call has left: then it is refused as ``busy``.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass

from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

from specivo_speech.api.auth import Principal
from specivo_speech.api.v1.errors import ApiError, ErrorCode, retry_later
from specivo_speech.api.v1.services import admission
from specivo_speech.core import quotas
from specivo_speech.core.settings_limits import RequestLimitSettings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin, lock_refused
from specivo_speech.store.repos import consumption, recognize_calls

# How long past its deadline a call may take to be recorded (a recognition that outlives a
# 504 writes its record when it ends); later its audio counts nothing until then.
GRACE_SECS = 60.0
MAX_WAIT_SECS = 2.0


@dataclass(frozen=True)
class Call:
    """The call that asks: its row's id, its audio, and its deadline (seconds in all, and
    left now)."""

    id: uuid.UUID
    audio_ms: int
    deadline_secs: float
    left_secs: float


def _reserve(
    conn: Connection, tenant: TenantContext, held: object, call: Call, settings: RequestLimitSettings
) -> ApiError | None:
    """Add the call's row, or say why not (nothing is written then)."""
    recognize_calls.lock(conn, tenant, min(MAX_WAIT_SECS, max(0.1, call.left_secs / 2)))
    used = consumption.recognized_audio(conn, tenant)
    over = admission.recognize_over(held, settings, used.total, call.audio_ms)
    if over is None:
        recognize_calls.reserve(conn, tenant, call.id, call.audio_ms, call.deadline_secs + GRACE_SECS)
        return None
    if admission.recognize_over(held, settings, used.recorded, call.audio_ms) is not None:
        return admission.quota_exceeded(conn, over, "day")
    return admission.calls_in_flight(over, math.ceil(call.deadline_secs))


async def reserve(principal: Principal, call: Call, settings: RequestLimitSettings) -> bool:
    """Count this call from now on, or refuse it. False: the tenant has no such quota, so
    there is nothing to give back."""
    held = principal.tenant_quotas
    if not quotas.limit(held, quotas.RECOGNIZE_SECONDS_PER_DAY, settings):
        return False
    alone = admission.recognize_over(held, settings, 0, call.audio_ms)
    if alone is not None:
        raise admission.never_fits(alone)
    try:
        async with abegin(principal.tenant) as conn:
            refused = await conn.run_sync(_reserve, principal.tenant, held, call, settings)
    except DBAPIError as exc:
        if not lock_refused(exc):
            raise
        raise retry_later(503, ErrorCode.BUSY, "Too many calls of this tenant at once; retry shortly.", 1) from exc
    if refused is not None:
        raise refused
    return True
