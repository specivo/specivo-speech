"""Every row with a UUID v7 id keeps the id's time as its ``created_at``.

The list filters ``created_after`` / ``created_before`` compare the time inside the id;
``created_at`` is what a client sees. Both must be the same instant, so the id clock is
pinned here to a time the database's ``now()`` can never be.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import Table, select

from specivo_speech.core import keys
from specivo_speech.core.ids import id_time
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import outbox
from specivo_speech.store.tables import api_keys, files, jobs, outbox_events, tenants, transcripts
from tests import helpers
from tests.conftest import make_tenant, store_key
from tests.v1 import create_job

# Also run on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = pytest.mark.both_dialects

PINNED = datetime(2026, 6, 1, 12, 0, 0, 123456, tzinfo=UTC)
PINNED_MS = datetime(2026, 6, 1, 12, 0, 0, 123000, tzinfo=UTC)


def _created(table: Table) -> list[tuple[uuid.UUID, datetime]]:
    with guard.unguarded(), begin() as conn:
        return [(r.id, r.created_at) for r in conn.execute(select(table.c.id, table.c.created_at))]


def _assert_from_ids(table: Table, expected_count: int) -> None:
    rows = [(i, at) for i, at in _created(table) if id_time(i) == PINNED_MS]
    assert len(rows) == expected_count, f"{table.name}: {rows}"
    assert all(at == PINNED_MS for _, at in rows), f"{table.name}: {rows}"


def test_tenants_and_keys(db, monkeypatch: pytest.MonkeyPatch) -> None:
    helpers.pin_id_clock(monkeypatch, PINNED)
    tenant = make_tenant("east")
    store_key(tenant, keys.KEY_PREFIX + "east-read-key-for-the-created-at-test-04", ["read"])
    _assert_from_ids(tenants, 1)
    _assert_from_ids(api_keys, 1)


def test_outbox_events(north, monkeypatch: pytest.MonkeyPatch) -> None:
    helpers.pin_id_clock(monkeypatch, PINNED)
    with begin(north.context) as conn:
        outbox.add(conn, north.context, event_type="job.succeeded", subject_id=None, payload={})
    _assert_from_ids(outbox_events, 1)


async def test_files_jobs_and_transcripts(
    client: AsyncClient, north, test_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers.pin_id_clock(monkeypatch, PINNED)
    job = await create_job(client)
    assert datetime.fromisoformat(job["created_at"]) == PINNED_MS
    store = helpers.store_of(test_settings)
    helpers.add_recognition_copy(store, north.context, uuid.UUID(job["input_file_id"]))  # a derived file
    helpers.succeed(helpers.claim(), store)
    _assert_from_ids(files, 2)
    _assert_from_ids(jobs, 1)
    _assert_from_ids(transcripts, 1)
