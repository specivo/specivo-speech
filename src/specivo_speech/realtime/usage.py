"""The usage record of a recognize call: who, which model, how much audio and compute.

One row of ``usage_records`` (``kind`` ``recognize``) per answered call, written after the
answer was sent (a background task of the response), so the database round trip adds
nothing to the client's latency. No text, no audio, no file name. A failed write is logged
(with the request id only) and does not change the answer already sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from specivo_speech.api.auth import Principal
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import usage
from specivo_speech.store.repos.usage import Usage

log = logging.getLogger("realtime.usage")

KIND = "recognize"


@dataclass(frozen=True)
class RecognizeUsage:
    principal: Principal
    model_id: str
    audio_ms: int
    compute_ms: int
    device: str
    request_id: str


async def record(item: RecognizeUsage) -> None:
    tenant = item.principal.tenant
    entry = Usage(
        kind=KIND,
        key_id=item.principal.key_id,
        model_id=item.model_id,
        audio_ms=item.audio_ms,
        compute_ms=item.compute_ms,
        device=item.device,
    )
    try:
        async with abegin(tenant) as conn:
            await conn.run_sync(usage.add, tenant, entry)
    except Exception as exc:
        log.warning("request %s: usage record not written: %s", item.request_id, type(exc).__name__)
