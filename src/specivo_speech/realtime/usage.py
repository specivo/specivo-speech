"""The usage record of a recognize call: who, which model, how much audio and compute.

One row of ``usage_records`` (``kind`` ``recognize``) per call that reached the model or
its silence shortcut:

- an answered call (200): written after the answer was sent (a background task of the
  response), so the database round trip adds nothing to the client's latency;
- a call answered 504 ``deadline_exceeded``: the model went on with it after the answer
  (the gate stays taken until it ends), so it used the compute of an answered call. Its
  row is written once that recognition really ends, with ``compute_ms`` the time it
  really ran (``record_when_done``). A worker stopped before that writes no row.

No row for a call refused before the model (401, 403, 408, 413, 415, 422, 503 ``busy``
or ``not_ready``, bad audio). No text, no audio, no file name. A failed write is logged
(with the request id only) and does not change the answer already sent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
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


# Rows of abandoned recognitions being written (kept referenced until they finish).
_pending: set[asyncio.Task[None]] = set()
# Set by the worker's shutdown: recognitions that end from now on write no row.
_closing = False


def record_when_done(finished: asyncio.Future[int], usage_of: Callable[[int], RecognizeUsage]) -> None:
    """Write the row of a recognition the caller no longer waits for (504), once
    ``finished`` resolves to the milliseconds it really ran (whether the recognition
    succeeded or failed). Nothing when it was cancelled or the worker is stopping."""

    def write(done: asyncio.Future[int]) -> None:
        if done.cancelled() or _closing:
            return
        task = asyncio.ensure_future(record(usage_of(done.result())))
        _pending.add(task)
        task.add_done_callback(_pending.discard)

    finished.add_done_callback(write)


async def close() -> None:
    """At the worker's shutdown, before the engine is disposed: no new rows of abandoned
    recognitions, and the ones being written finish."""
    global _closing
    _closing = True
    await asyncio.gather(*_pending, return_exceptions=True)


def reopen() -> None:
    """After ``close``: rows are written again (a new app in the same process, tests)."""
    global _closing
    _closing = False
