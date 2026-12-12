"""``recognize_seconds_per_day``: the calls in flight count too. Added in 0.4.0.

Two checks, and no query for a tenant without the quota:

1. ``check``, before the body is read: 429 once the day's audio is used up.
2. ``reserve``, once the length of the call is known and before its model runs. The call's
   audio is committed as a row of ``recognize_calls``; then the day's usage and every call in
   flight are read, whichever realtime process has them, and the call is refused (its row
   deleted) when it does not fit.

The row is committed before the sum is read, so of two calls at the same moment at least
one sees the other: the quota is never passed. The other side of it is that at the very end
of the quota both may be refused where one would have fitted. No lock is taken: a call never
waits for another one, nor for the tenant's batch submissions. The cost is one insert and
one read by the tenant's indexes.

The usage record of the call replaces its row in one transaction (``usage.record``); a call
that ends without a record gives it back (``usage.AbandonedRows.release``). When the process
is killed the row stops counting after the call's deadline plus ``GRACE_SECS``.
"""

from __future__ import annotations

import uuid

from specivo_speech.api.auth import Principal
from specivo_speech.api.v1.errors import ApiError
from specivo_speech.api.v1.services import admission
from specivo_speech.core import quotas
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import get_settings
from specivo_speech.store.engine import abegin, aread
from specivo_speech.store.repos import consumption, recognize_calls

# How long past its deadline a call may take to be recorded (a recognition that outlives a
# 504 writes its record when it ends); later its audio counts nothing until then.
GRACE_SECS = 60.0


def _limited(principal: Principal) -> bool:
    return bool(quotas.limit(principal.tenant_quotas, quotas.RECOGNIZE_SECONDS_PER_DAY, get_settings()))


async def _refusal(principal: Principal, audio_ms: int = 0, call_id: uuid.UUID | None = None) -> ApiError | None:
    """The 429 of a call of ``audio_ms`` (``call_id``: its own row, not counted twice)."""
    async with aread() as conn:
        used = await conn.run_sync(consumption.recognized_audio_ms, principal.tenant, call_id)
    over = admission.recognize_over(principal.tenant_quotas, get_settings(), used, audio_ms)
    if over is None:
        return None
    async with abegin(principal.tenant) as conn:
        if call_id is not None:
            await conn.run_sync(recognize_calls.settle, principal.tenant, call_id)
        return await conn.run_sync(admission.quota_exceeded, over, "day")


async def check(principal: Principal) -> None:
    """429 ``quota_exceeded`` once the tenant's recognize audio of the UTC day is used up."""
    if _limited(principal) and (refused := await _refusal(principal)) is not None:
        raise refused


async def reserve(principal: Principal, audio_ms: int, deadline_secs: float) -> uuid.UUID | None:
    """Count this call from now on, or refuse it. The id of its row; None without a quota."""
    if not _limited(principal):
        return None
    alone = admission.recognize_over(principal.tenant_quotas, get_settings(), 0, audio_ms)
    if alone is not None:
        raise admission.never_fits(alone)
    call_id = new_id()
    async with abegin(principal.tenant) as conn:
        await conn.run_sync(recognize_calls.reserve, principal.tenant, call_id, audio_ms, deadline_secs + GRACE_SECS)
    refused = await _refusal(principal, audio_ms, call_id)
    if refused is not None:
        raise refused
    return call_id
