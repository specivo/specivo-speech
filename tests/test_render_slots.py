"""Render slots: a request that goes away keeps its slot until its render is done."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from specivo_speech.api.v1.errors import ApiError
from specivo_speech.api.v1.schemas.transcripts import TranscriptFormat, TranscriptQuery
from specivo_speech.api.v1.services import transcripts as service


def _reading(per_tenant: int = 2, threads: int = 16) -> Any:
    settings = SimpleNamespace(
        transcript_renders_per_tenant=per_tenant,
        render_slots=lambda: max(1, threads // 4),
    )
    return SimpleNamespace(tenant=SimpleNamespace(tenant_id=uuid.uuid4()), store=None, settings=settings)


async def test_a_cancelled_request_keeps_its_slot_until_the_render_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    started, finish = asyncio.Event(), asyncio.Event()

    async def blob_io(*_: Any) -> bytes:
        started.set()
        await finish.wait()
        return b"done"

    monkeypatch.setattr(service, "blob_io", blob_io)
    reading = _reading()
    row: Any = SimpleNamespace(blob_key="k")
    blobs: Any = None
    request = asyncio.create_task(
        service._render_bounded(reading, blobs, row, TranscriptQuery(format=TranscriptFormat.VTT))
    )
    await started.wait()
    request.cancel()
    await asyncio.sleep(0)
    assert service.RENDERS.active.get(reading.tenant.tenant_id) == 1  # the render still runs
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert service.RENDERS.active.get(reading.tenant.tenant_id, 0) == 0


async def test_the_process_bound_counts_every_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(service.RENDERS.active, uuid.uuid4(), 1)
    with pytest.raises(ApiError) as refused:
        async with service.RENDERS.slot(_reading().tenant, 2, 1):
            pass
    assert refused.value.status == 503
