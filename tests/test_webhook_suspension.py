"""Webhooks of a suspended tenant wait and go out once it is active again; those of a tenant
being deleted never go out. Neither holds up the other tenants."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from specivo_speech.core.ids import new_id
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import clock, outbox, tenants, webhook_deliveries, webhook_endpoints
from specivo_speech.store.tables import outbox_events
from specivo_speech.store.tables import webhook_deliveries as deliveries_table
from specivo_speech.store.tables import webhook_endpoints as endpoints_table
from specivo_speech.store.types import utc_after
from specivo_speech.webhooks import dispatch
from tests.conftest import Tenant, auth_headers, other_headers
from tests.webhook_receiver import Receiver, Reply, running_receiver
from tests.webhooks_kit import config, local_settings, register, set_delivery, set_endpoint

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

EVENTS = ["file.deleted"]


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path, webhook_sends_per_minute=0)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


def _status(tenant: Tenant, status: str) -> None:
    with begin() as conn:
        if status == "deleting":
            assert tenants.mark_deleting(conn, tenant.id)
        else:
            assert tenants.set_status(conn, tenant.id, status)


def _event(tenant: Tenant, name: str) -> uuid.UUID:
    with begin(tenant.context) as conn:
        return outbox.write(conn, tenant.context, outbox.NewEvent("file.deleted", new_id(), {"file": {"id": name}}))


def _rows(table: Any, tenant: Tenant) -> list[dict[str, Any]]:
    with guard.unguarded(), begin() as conn:
        stmt = select(table).where(table.c.tenant_id == tenant.id).order_by(table.c.id)
        return [dict(r) for r in conn.execute(stmt).mappings()]


def _sent(receiver: Receiver) -> list[str]:
    return [json.loads(r.body)["data"]["file"]["id"] for r in receiver.received]


async def _endpoints(client: AsyncClient, receiver: Receiver) -> tuple[dict[str, Any], dict[str, Any]]:
    """(north's, south's)."""
    return (
        await register(client, receiver.url, events=EVENTS, headers=auth_headers()),
        await register(client, receiver.url, events=EVENTS, headers=other_headers()),
    )


@pytest.mark.parametrize("status", ["suspended", "deleting"])
async def test_the_fan_out_leaves_the_events_and_serves_the_others(client, receiver, north, south, status):
    await _endpoints(client, receiver)
    waiting = [_event(north, f"north-{i}") for i in range(3)]
    _event(south, "south")
    _status(north, status)
    # A batch smaller than north's backlog, which is older: it must not fill the batch.
    assert dispatch.fan_out(batch=1) == 1
    dispatch.deliver_due(config())
    assert _sent(receiver) == ["south"]
    assert [(e["id"], e["dispatched_at"]) for e in _rows(outbox_events, north)] == [(i, None) for i in waiting]
    assert _rows(deliveries_table, north) == []


async def test_the_pending_gauge_leaves_out_what_waits_for_an_activation(client, receiver, north, south):
    await _endpoints(client, receiver)
    _event(north, "north")
    _event(south, "south")
    dispatch.fan_out()
    counted = []
    for status in ("active", "suspended", "active"):
        _status(north, status)
        with begin() as conn:
            counted.append(webhook_deliveries.count_pending(conn))
    assert counted == [2, 1, 2]


@pytest.mark.parametrize("status", ["suspended", "deleting"])
async def test_the_claim_leaves_the_deliveries_and_serves_the_others(client, receiver, north, south, status):
    await _endpoints(client, receiver)
    for i in range(6):
        _event(north, f"north-{i}")
    _event(south, "south")
    assert dispatch.fan_out() == 7
    before = _rows(deliveries_table, north)
    _status(north, status)
    # The claim looks at four times its batch of due rows: all of them would be north's.
    assert [o.ok for o in dispatch.deliver_due(config(), batch=1)] == [True]
    assert dispatch.deliver_due(config()) == []
    assert _sent(receiver) == ["south"]
    assert _rows(deliveries_table, north) == before  # pending, due, no attempt counted


async def test_what_waited_goes_out_after_the_activation(client, receiver, north, south):
    endpoint, _ = await _endpoints(client, receiver)
    _event(north, "queued")
    dispatch.fan_out()
    _event(north, "not-fanned-out")
    _status(north, "suspended")
    _event(north, "while-suspended")  # a running job's, or retention's
    assert dispatch.fan_out() == 0 and dispatch.deliver_due(config()) == []
    _status(north, "active")
    assert dispatch.fan_out() == 2
    assert [o.ok for o in dispatch.deliver_due(config())] == [True] * 3
    assert sorted(_sent(receiver)) == ["not-fanned-out", "queued", "while-suspended"]
    assert {(d["status"], d["attempts"]) for d in _rows(deliveries_table, north)} == {("succeeded", 1)}
    assert dispatch.fan_out() == 0 and dispatch.deliver_due(config()) == []  # once
    shown = await client.get(f"/v1/webhook-endpoints/{endpoint['id']}", headers=auth_headers())
    assert shown.json()["enabled"] is True


async def test_a_delivery_keeps_its_place_in_the_retry_schedule(client, receiver, north):
    await _endpoints(client, receiver)
    receiver.script.append(Reply(500, b"try later"))
    _event(north, "retried")
    dispatch.fan_out()
    dispatch.deliver_due(config(schedule=(0.0, 0.0)))
    _status(north, "suspended")
    assert dispatch.deliver_due(config(schedule=(0.0, 0.0))) == []
    [row] = _rows(deliveries_table, north)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    _status(north, "active")
    assert [o.ok for o in dispatch.deliver_due(config(schedule=(0.0, 0.0)))] == [True]
    [row] = _rows(deliveries_table, north)
    assert (row["status"], row["attempts"]) == ("succeeded", 2)


async def test_an_old_delivery_still_goes_out(client, receiver, north):
    """The sweep deletes finished deliveries only: one that waited longer than they are kept
    is sent all the same."""
    await _endpoints(client, receiver)
    _event(north, "old")
    dispatch.fan_out()
    [row] = _rows(deliveries_table, north)
    set_delivery(row["id"], next_attempt_at=utc_after(-90 * 86400))
    _event(north, "old-event")
    _status(north, "suspended")
    assert dispatch.prune(keep_secs=-60) == 0  # everything there is older than that
    _status(north, "active")
    dispatch.fan_out()
    dispatch.deliver_due(config())
    assert sorted(_sent(receiver)) == ["old", "old-event"]


async def test_the_suspension_is_no_failure_of_the_receiver(client, receiver, north, south):
    """An endpoint that had begun to fail before a long suspension is not turned off by its
    first failure after it; another tenant's run of failures stays."""
    mine, theirs = await _endpoints(client, receiver)
    with begin() as conn:
        long_ago = clock.now(conn) - timedelta(days=10)
    for endpoint in (mine, theirs):
        set_endpoint(endpoint["id"], failing_since=long_ago)
    _event(north, "late")
    dispatch.fan_out()
    _status(north, "suspended")
    _status(north, "active")
    receiver.script.append(Reply(500, b"still starting"))
    [outcome] = dispatch.deliver_due(config(schedule=(0.0,)))
    assert not outcome.ok
    [endpoint] = _rows(endpoints_table, north)
    assert endpoint["enabled"] is True and endpoint["failing_since"] > long_ago
    [other] = _rows(endpoints_table, south)
    assert other["failing_since"] == long_ago


async def test_activating_an_active_tenant_keeps_the_run_of_failures(client, receiver, north):
    endpoint, _ = await _endpoints(client, receiver)
    with begin() as conn:
        since = clock.now(conn) - timedelta(days=1)
    set_endpoint(endpoint["id"], failing_since=since)
    _status(north, "active")
    assert [e["failing_since"] for e in _rows(endpoints_table, north)] == [since]


async def test_an_attempt_already_running_is_recorded(client, receiver, north):
    await _endpoints(client, receiver)
    _event(north, "running")
    dispatch.fan_out()
    [claimed] = dispatch.claim(config(), 10)
    _status(north, "suspended")
    assert dispatch.deliver(claimed, config()).ok
    assert [d["status"] for d in _rows(deliveries_table, north)] == ["succeeded"]


async def test_the_purge_deletes_what_waited(client, receiver, north, south, test_settings):
    from specivo_speech.core.settings import RetentionSettings
    from specivo_speech.housekeeper.retention import RetentionSweeper
    from specivo_speech.store.repos import webhook_sends
    from specivo_speech.store.tables import webhook_send_buckets
    from tests import helpers

    await _endpoints(client, receiver)
    _event(north, "queued")
    dispatch.fan_out()
    _event(north, "not-fanned-out")
    with begin(north.context) as conn:
        webhook_sends.take(conn, north.context, 5)
    _status(north, "deleting")
    sweeper = RetentionSweeper(helpers.store_of(test_settings), RetentionSettings().retention_limits(), batch=50)
    assert sweeper.run_once().tenants_purged == 1
    assert dispatch.fan_out() == 0 and dispatch.deliver_due(config()) == []
    assert receiver.received == []
    assert _rows(outbox_events, north) == _rows(deliveries_table, north) == []
    with guard.unguarded(), begin() as conn:
        assert conn.execute(select(webhook_send_buckets)).first() is None


def test_the_repositories_name_the_tenants_they_serve(north: Tenant, south: Tenant):
    """Without a receiver: what ``pending`` and ``claim_due`` find by tenant status."""
    for tenant in (north, south):
        with begin(tenant.context) as conn:
            endpoint = webhook_endpoints.create(
                conn,
                tenant.context,
                webhook_endpoints.NewEndpoint(new_id(), "https://example.com/h", None, EVENTS, "v1.k.s"),
            )
            event_id = outbox.write(conn, tenant.context, outbox.NewEvent("file.deleted", new_id(), {}))
            webhook_deliveries.add(
                conn,
                tenant.context,
                webhook_deliveries.NewDelivery(endpoint.id, event_id, "file.deleted", new_id(), "{}"),
            )
    for status, served in (("active", {north.id, south.id}), ("suspended", {south.id}), ("deleting", {south.id})):
        _status(north, status)
        with begin() as conn:
            assert {e.tenant_id for e in outbox.pending(conn)} == served
            claimed = webhook_deliveries.claim_due(conn, webhook_deliveries.ClaimLimits(10, 4, 60))
            assert {c.tenant_id for c in claimed} == served
            conn.rollback()
