"""Webhook delivery end to end: outbox, fan-out, signed requests to a local receiver,
retries with backoff, giving up, redelivery, endpoint health, leases, the loop.

The receiver runs on 127.0.0.1; the settings allow loopback (``EGRESS_ALLOW_CIDRS`` and
``WEBHOOK_ALLOW_HTTP_LOOPBACK``), as a deployment with a receiver on the same machine would.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from specivo_speech.core import tracing
from specivo_speech.core.tenant import TenantContext
from specivo_speech.net.egress import EgressPolicy
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import outbox, webhook_deliveries
from specivo_speech.store.types import utc_after, utcnow
from specivo_speech.webhooks import dispatch, signing
from tests import helpers, v1
from tests.conftest import Tenant, auth_headers, other_headers
from tests.webhook_receiver import Receiver, Reply, running_receiver
from tests.webhooks_kit import config, local_settings, make_all_due, register, set_delivery, set_endpoint

# Also run on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = pytest.mark.both_dialects


@pytest.fixture
def test_settings(tmp_path):
    # Many pings make the backlogs here: the limit of `test` (tests/test_webhooks_routing.py) is off.
    return local_settings(tmp_path, webhook_sends_per_minute=0)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


async def _succeeded_job(client: AsyncClient, test_settings) -> str:
    job = await v1.create_job(client)
    claimed = helpers.claim()
    assert str(claimed.id) == job["id"]
    helpers.succeed(claimed, helpers.store_of(test_settings))
    return job["id"]


def _fail_for_good(job) -> None:
    """Through ``queue.failures.record_failure``, as a worker records a failure no retry can
    fix: the failure and its ``job.failed`` outbox event in one transaction."""
    from specivo_speech.queue.config import QueueConfig
    from specivo_speech.queue.failures import record_failure
    from specivo_speech.stages.errors import PermanentStageError

    outcome = record_failure(job, PermanentStageError("no_speech"), helpers.WORKER, QueueConfig())
    assert outcome is not None and outcome.status == "failed"


def _verified(endpoint: dict[str, Any], received) -> dict[str, Any]:
    signing.verify(endpoint["secret"], received.body, received.headers, now=int(time.time()))
    assert received.headers["content-type"] == "application/json"
    assert received.headers["user-agent"].startswith("specivo-speech-webhooks/")
    return json.loads(received.body)


async def _deliveries(client: AsyncClient, **query: str) -> list[dict[str, Any]]:
    resp = await client.get("/v1/webhook-deliveries", params=query, headers=auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


# -- the done condition ---------------------------------------------------------------


async def test_a_receiver_gets_one_signed_event_per_job(client, receiver, test_settings):
    endpoint = await register(client, receiver.url)
    job_id = await _succeeded_job(client, test_settings)

    assert dispatch.fan_out() == 1
    outcomes = dispatch.deliver_due(config())
    assert [o.ok for o in outcomes] == [True]
    assert dispatch.fan_out() == 0 and dispatch.deliver_due(config()) == []  # once

    assert len(receiver.received) == 1
    request = receiver.received[0]
    assert request.path == "/hooks/speech"
    body = _verified(endpoint, request)
    assert body["type"] == "job.succeeded" and body["id"] == request.headers["webhook-id"]
    shown = (await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())).json()
    assert body["data"] == {"job": shown}  # the job as GET /v1/jobs/{id} renders it
    assert shown["status"] == "succeeded" and shown["result"]["transcript_id"]
    assert shown["result"]["transcript_expires_at"], "the transcript's expiry, as the API shows it (added in 0.3.0)"

    [delivery] = await _deliveries(client, job_id=job_id)
    assert (delivery["status"], delivery["attempts"], delivery["last_status_code"]) == ("succeeded", 1, 200)
    assert delivery["event_id"] == body["id"] and delivery["last_response"] == "ok"


async def test_and_gets_it_again_after_answering_500_once(client, receiver, test_settings):
    endpoint = await register(client, receiver.url)
    receiver.script.append(Reply(500, b"try later"))
    job_id = await _succeeded_job(client, test_settings)
    dispatch.fan_out()

    [first] = dispatch.deliver_due(config(schedule=(0.0,)))
    assert (first.ok, first.status_code, first.error, first.retry_in) == (False, 500, "http_status", 0.0)
    [delivery] = await _deliveries(client, job_id=job_id)
    assert (delivery["status"], delivery["attempts"], delivery["last_response"]) == ("pending", 1, "try later")

    [second] = dispatch.deliver_due(config(schedule=(0.0,)))
    assert second.ok
    assert len(receiver.received) == 2
    one, two = receiver.received
    assert one.headers["webhook-id"] == two.headers["webhook-id"] and one.body == two.body
    for request in (one, two):
        _verified(endpoint, request)
    [delivery] = await _deliveries(client, job_id=job_id)
    assert (delivery["status"], delivery["attempts"], delivery["last_error"]) == ("succeeded", 2, None)


async def test_each_attempt_is_a_span_in_the_jobs_trace_and_the_receiver_gets_no_trace(
    client, receiver, test_settings, north: Tenant
):
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    endpoint = await register(client, f"{receiver.url}?token=marker")
    receiver.script.append(Reply(500, b"marker"))
    file = await v1.upload(client)
    trace = f"00-{'a1' * 16}-{'b2' * 8}-01"
    created = await client.post(
        "/v1/transcriptions", json={"file_id": file["id"]}, headers={**auth_headers(), "traceparent": trace}
    )
    assert created.status_code == 202, created.text
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    dispatch.fan_out()
    tracing.use_provider(provider)
    try:
        for _ in range(2):
            assert len(dispatch.deliver_due(config(schedule=(0.0,)))) == 1
        ping = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
        assert ping.status_code == 202, ping.text
        dispatch.deliver_due(config())
        spans = exporter.get_finished_spans()
    finally:
        tracing.shutdown()

    [delivery] = await _deliveries(client, job_id=created.json()["id"])
    shared = {
        "webhook.delivery.id": delivery["id"],
        "webhook.endpoint.id": endpoint["id"],
        "webhook.event.type": "job.succeeded",
        "tenant.id": str(north.context.tenant_id),
    }
    first, second, pinged = [s for s in spans if s.name == "webhook.delivery"]
    assert dict(first.attributes) == {
        **shared,
        "webhook.attempt": 1,
        "http.response.status_code": 500,
        "outcome": "retry",
        "error.code": "http_status",
    }
    assert dict(second.attributes) == {
        **shared,
        "webhook.attempt": 2,
        "http.response.status_code": 200,
        "outcome": "delivered",
    }
    for span in (first, second):
        assert span.kind is SpanKind.CLIENT
        assert format(span.context.trace_id, "032x") == "a1" * 16
        assert span.parent is not None and format(span.parent.span_id, "016x") == "b2" * 8
    assert (first.status.status_code, first.status.description) == (StatusCode.ERROR, "http_status")
    assert pinged.parent is None  # a ping is about no job
    assert not any("marker" in span.to_json() for span in spans)
    assert receiver.received and not any(
        name in request.headers for request in receiver.received for name in ("traceparent", "tracestate")
    )


# -- events -----------------------------------------------------------------------------


async def test_a_failed_job_sends_job_failed(client, receiver):
    endpoint = await register(client, receiver.url)
    job = await v1.create_job(client)
    _fail_for_good(helpers.claim())
    dispatch.fan_out()
    dispatch.deliver_due(config())
    body = _verified(endpoint, receiver.received[0])
    assert body["type"] == "job.failed"
    assert body["data"]["job"]["id"] == job["id"] and body["data"]["job"]["status"] == "failed"
    assert body["data"]["job"]["error"]["code"] == "no_speech"


async def test_a_cancelled_job_sends_job_cancelled(client, receiver):
    endpoint = await register(client, receiver.url)
    job = await v1.create_job(client)
    resp = await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
    assert resp.status_code == 200
    dispatch.fan_out()
    dispatch.deliver_due(config())
    body = _verified(endpoint, receiver.received[0])
    assert body["type"] == "job.cancelled" and body["data"]["job"]["status"] == "cancelled"


async def test_only_subscribed_enabled_endpoints_get_an_event(client, receiver, test_settings):
    failures_only = await register(client, receiver.url, events=["job.failed"])
    off = await register(client, receiver.url)
    resp = await client.patch(f"/v1/webhook-endpoints/{off['id']}", json={"enabled": False}, headers=auth_headers())
    assert resp.status_code == 200
    await _succeeded_job(client, test_settings)
    assert dispatch.fan_out() == 0
    with begin() as conn:
        assert outbox.pending(conn) == []  # dispatched although nobody receives it
    assert failures_only["id"] and receiver.received == []


async def test_a_job_deleted_before_fan_out_sends_its_id_and_status(client, receiver, test_settings):
    endpoint = await register(client, receiver.url)
    job_id = await _succeeded_job(client, test_settings)
    assert (await client.delete(f"/v1/jobs/{job_id}", headers=auth_headers())).status_code == 204
    dispatch.fan_out()
    dispatch.deliver_due(config())
    body = _verified(endpoint, receiver.received[0])
    assert body["data"] == {"job": {"id": job_id, "status": "succeeded"}}


async def test_a_ping_is_signed_like_an_event(client, receiver):
    endpoint = await register(client, receiver.url)
    resp = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    assert resp.status_code == 202 and resp.json()["status"] == "pending"
    assert resp.headers["location"] == f"/v1/webhook-deliveries/{resp.json()['id']}"
    dispatch.deliver_due(config())
    body = _verified(endpoint, receiver.received[0])
    assert body["type"] == "ping" and body["data"] == {"endpoint_id": endpoint["id"]}


async def test_after_a_rotation_both_secrets_sign_for_a_day(client, receiver):
    endpoint = await register(client, receiver.url)
    rotated = (
        await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/rotate-secret", headers=auth_headers())
    ).json()
    assert rotated["secret"] != endpoint["secret"]
    expires = datetime.fromisoformat(rotated["previous_secret_expires_at"])
    assert timedelta(hours=23) < expires - datetime.now(UTC) <= timedelta(hours=24, minutes=1)
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    dispatch.deliver_due(config())
    request = receiver.received[0]
    assert len(request.headers["webhook-signature"].split(" ")) == 2
    _verified(endpoint, request)
    _verified(rotated, request)
    # Once the old one expires, only the new one signs.
    set_endpoint(endpoint["id"], previous_secret_expires_at=utc_after(-1))
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    dispatch.deliver_due(config())
    assert len(receiver.received[1].headers["webhook-signature"].split(" ")) == 1
    _verified(rotated, receiver.received[1])


# -- retries ----------------------------------------------------------------------------


async def test_backoff_follows_the_schedule_and_then_gives_up(client, receiver, test_settings):
    await register(client, receiver.url)
    receiver.script.extend([Reply(503), Reply(500), Reply(502), Reply(200)])
    job_id = await _succeeded_job(client, test_settings)
    dispatch.fan_out()
    cfg = config(schedule=(10.0, 60.0))

    for attempt, wait in ((1, 10.0), (2, 60.0)):
        before = helpers.db_now()
        [outcome] = dispatch.deliver_due(cfg)
        assert outcome.retry_in == wait
        [delivery] = await _deliveries(client, job_id=job_id)
        assert (delivery["status"], delivery["attempts"]) == ("pending", attempt)
        due_in = (datetime.fromisoformat(delivery["next_attempt_at"]) - before).total_seconds()
        assert wait - 2 < due_in < wait + 5
        assert dispatch.deliver_due(cfg) == []  # not due yet
        make_all_due()

    [last] = dispatch.deliver_due(cfg)
    assert (last.ok, last.retry_in, last.status_code) == (False, None, 502)
    [delivery] = await _deliveries(client, job_id=job_id)
    assert (delivery["status"], delivery["attempts"], delivery["next_attempt_at"]) == ("failed", 3, None)
    make_all_due()
    assert dispatch.deliver_due(cfg) == []
    assert len(receiver.received) == 3


async def test_attempts_that_never_report_count_and_end_the_delivery(client, receiver, test_settings, caplog):
    """A housekeeper that dies in each attempt: the delivery ends, the receiver is not blamed."""
    from specivo_speech.core.metrics import REGISTRY

    endpoint = await register(client, receiver.url)
    job_id = await _succeeded_job(client, test_settings)
    dispatch.fan_out()
    cfg = config(schedule=(10.0, 60.0), disable_after_secs=0.0)  # three attempts
    for number in (1, 2, 3):
        assert len(dispatch.claim(cfg, 10)) == 1
        assert dispatch.claim(cfg, 10) == []  # leased
        [delivery] = await _deliveries(client, job_id=job_id)
        assert (delivery["status"], delivery["attempts"]) == ("pending", number)
        set_delivery(delivery["id"], next_attempt_at=utcnow(), lease_expires_at=utcnow())

    def failed() -> float:
        return REGISTRY.get_sample_value("speech_webhook_deliveries_total", {"result": "failed"}) or 0.0

    before = failed()
    with caplog.at_level("INFO", logger="daemon.webhooks"):
        assert dispatch.claim(cfg, 10) == []
    [delivery] = await _deliveries(client, job_id=job_id)
    assert (delivery["status"], delivery["attempts"], delivery["last_error"]) == ("failed", 3, "internal_error")
    assert delivery["next_attempt_at"] is None and failed() == before + 1
    assert f"Webhook delivery {delivery['id']} failed for good after 3 attempts (internal_error)" in caplog.text
    make_all_due()
    assert dispatch.claim(cfg, 10) == [] and failed() == before + 1  # closed once
    shown = (await client.get(f"/v1/webhook-endpoints/{endpoint['id']}", headers=auth_headers())).json()
    assert shown["enabled"] and shown["failing_since"] is None
    assert receiver.received == []


async def test_a_lost_attempt_moves_the_next_one_along_the_schedule(client, receiver, test_settings):
    await register(client, receiver.url)
    job_id = await _succeeded_job(client, test_settings)
    dispatch.fan_out()
    cfg = config(schedule=(10.0, 60.0))
    [lost] = dispatch.claim(cfg, 10)
    set_delivery(lost.id, next_attempt_at=utcnow(), lease_expires_at=utcnow())
    receiver.script.append(Reply(500))
    [second] = dispatch.deliver_due(cfg)
    assert second.retry_in == 60.0
    make_all_due()
    assert [o.ok for o in dispatch.deliver_due(cfg)] == [True]
    [delivery] = await _deliveries(client, job_id=job_id)
    assert (delivery["status"], delivery["attempts"]) == ("succeeded", 3)


async def test_an_endpoint_failing_for_three_days_is_turned_off(client, receiver, test_settings):
    endpoint = await register(client, receiver.url)
    receiver.script.extend([Reply(500), Reply(500)])
    await _succeeded_job(client, test_settings)
    dispatch.fan_out()
    dispatch.deliver_due(config(schedule=(0.0, 0.0)))
    shown = (await client.get(f"/v1/webhook-endpoints/{endpoint['id']}", headers=auth_headers())).json()
    assert shown["enabled"] and shown["failing_since"] is not None

    set_endpoint(endpoint["id"], failing_since=datetime.now(UTC) - timedelta(days=3, minutes=1))
    dispatch.deliver_due(config(schedule=(0.0, 0.0)))
    shown = (await client.get(f"/v1/webhook-endpoints/{endpoint['id']}", headers=auth_headers())).json()
    assert (shown["enabled"], shown["disabled_reason"]) == (False, "failing")
    assert dispatch.deliver_due(config()) == []  # its pending delivery waits

    resp = await client.patch(f"/v1/webhook-endpoints/{endpoint['id']}", json={"enabled": True}, headers=auth_headers())
    assert resp.json()["enabled"] and resp.json()["failing_since"] is None and resp.json()["disabled_reason"] is None
    assert [o.ok for o in dispatch.deliver_due(config())] == [True]
    from tests.test_audit_log import audit_rows

    [disabled] = audit_rows("webhook_endpoint.auto_disabled")
    assert (disabled.actor_kind, disabled.target_id, disabled.details) == (
        "system",
        endpoint["id"],
        {"failing_days": 3.0},
    )
    assert [r.details["enabled"] for r in audit_rows("webhook_endpoint.updated")] == [True]


async def test_a_success_clears_the_failure_run(client, receiver, test_settings):
    endpoint = await register(client, receiver.url)
    receiver.script.append(Reply(500))
    await _succeeded_job(client, test_settings)
    dispatch.fan_out()
    dispatch.deliver_due(config())
    dispatch.deliver_due(config())
    shown = (await client.get(f"/v1/webhook-endpoints/{endpoint['id']}", headers=auth_headers())).json()
    assert shown["failing_since"] is None


# -- redelivery ---------------------------------------------------------------------------


async def test_redelivery_through_the_api(client, receiver, test_settings):
    endpoint = await register(client, receiver.url)
    job_id = await _succeeded_job(client, test_settings)
    dispatch.fan_out()
    [delivery] = await _deliveries(client, job_id=job_id)
    resp = await client.post(f"/v1/webhook-deliveries/{delivery['id']}/redeliver", headers=auth_headers())
    assert v1.error(resp, 409)["code"] == "webhook_delivery_pending"

    dispatch.deliver_due(config())
    resp = await client.post(f"/v1/webhook-deliveries/{delivery['id']}/redeliver", headers=auth_headers())
    assert resp.status_code == 202, resp.text
    again = resp.json()
    assert (again["status"], again["redelivery_of"], again["event_id"]) == (
        "pending",
        delivery["id"],
        delivery["event_id"],
    )
    assert resp.headers["location"] == f"/v1/webhook-deliveries/{again['id']}"
    dispatch.deliver_due(config())
    one, two = receiver.received
    assert one.body == two.body and one.headers["webhook-id"] == two.headers["webhook-id"]
    _verified(endpoint, two)
    shown = (await client.get(f"/v1/webhook-deliveries/{again['id']}", headers=auth_headers())).json()
    assert shown["status"] == "succeeded"

    await client.patch(f"/v1/webhook-endpoints/{endpoint['id']}", json={"enabled": False}, headers=auth_headers())
    resp = await client.post(f"/v1/webhook-deliveries/{delivery['id']}/redeliver", headers=auth_headers())
    assert v1.error(resp, 409)["code"] == "webhook_endpoint_disabled"


async def test_a_failed_delivery_can_be_redelivered(client, receiver, test_settings):
    await register(client, receiver.url)
    receiver.script.append(Reply(500))
    job_id = await _succeeded_job(client, test_settings)
    dispatch.fan_out()
    dispatch.deliver_due(config(schedule=()))
    [delivery] = await _deliveries(client, job_id=job_id, status="failed")
    resp = await client.post(f"/v1/webhook-deliveries/{delivery['id']}/redeliver", headers=auth_headers())
    assert resp.status_code == 202
    assert [o.ok for o in dispatch.deliver_due(config())] == [True]


# -- egress at delivery, secrets, leases, limits -------------------------------------------


async def test_the_address_is_checked_again_at_delivery(client, receiver):
    """Registered while loopback was allowed; the housekeeper's deployment does not allow it."""
    endpoint = await register(client, receiver.url)
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    [outcome] = dispatch.deliver_due(config(policy=EgressPolicy()))
    assert (outcome.ok, outcome.error, outcome.status_code) == (False, "address_not_allowed", None)
    assert receiver.received == []
    [delivery] = await _deliveries(client)
    assert delivery["last_error"] == "address_not_allowed"


async def test_a_secret_that_cannot_be_opened_fails_the_attempt(client, receiver):
    from specivo_speech.core.secrets import SecretBox

    endpoint = await register(client, receiver.url)
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    other = SecretBox("a-different-deployment-key-that-cannot-open-it")
    [outcome] = dispatch.deliver_due(config(box=other))
    assert outcome.error == "secret_unavailable" and receiver.received == []


async def test_a_lost_lease_records_nothing(client, receiver, north: Tenant):
    endpoint = await register(client, receiver.url)
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    cfg = config()
    [first] = dispatch.claim(cfg, 10)
    assert dispatch.claim(cfg, 10) == []  # held
    set_delivery(first.id, lease_expires_at=utc_after(-1), next_attempt_at=utcnow())
    [second] = dispatch.claim(cfg, 10)  # the lease ran out: another housekeeper takes it
    assert second.id == first.id and second.lease_token != first.lease_token
    outcome = webhook_deliveries.Outcome(True, 200, None, None)
    assert not dispatch.record(first, outcome, cfg)
    assert dispatch.record(second, outcome, cfg)


async def test_at_most_four_in_flight_per_endpoint(client, receiver):
    endpoint = await register(client, receiver.url)
    other = await register(client, receiver.url)
    for _ in range(6):
        await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    await client.post(f"/v1/webhook-endpoints/{other['id']}/test", headers=auth_headers())
    cfg = config(per_endpoint=4)
    claimed = dispatch.claim(cfg, 50)
    by_endpoint = {e: sum(1 for c in claimed if str(c.endpoint_id) == e) for e in (endpoint["id"], other["id"])}
    assert by_endpoint == {endpoint["id"]: 4, other["id"]: 1}
    assert dispatch.claim(cfg, 50) == []  # the other two wait for a free slot
    for c in claimed[:2]:
        dispatch.record(c, webhook_deliveries.Outcome(True, 200, None, None), cfg)
    assert len(dispatch.claim(cfg, 50)) == 2


async def test_old_deliveries_are_pruned(client, receiver, north: Tenant):
    endpoint = await register(client, receiver.url)
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    dispatch.deliver_due(config())
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    # The second one is pending: kept, however old.
    time.sleep(0.01)
    assert dispatch.prune(keep_secs=0) == 1
    with begin() as conn:
        left = webhook_deliveries.page(conn, north.context, webhook_deliveries.DeliveryFilter(), before=None, limit=10)
    assert [d.status for d in left] == ["pending"]


async def test_the_loop_delivers_in_the_background(client, receiver, test_settings):
    endpoint = await register(client, receiver.url)
    dispatcher = dispatch.Dispatcher(config()).start()
    try:
        await _succeeded_job(client, test_settings)
        deadline = time.monotonic() + 10
        while not receiver.received and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        dispatcher.stop()
    assert len(receiver.received) == 1
    assert _verified(endpoint, receiver.received[0])["type"] == "job.succeeded"


@pytest.mark.pg_only  # SKIP LOCKED
def test_two_housekeepers_fan_an_event_out_once(north: Tenant):
    """The fan-out takes each event under a row lock and marks it in the same transaction."""
    from specivo_speech.core.ids import new_id
    from specivo_speech.store.repos import webhook_endpoints

    with begin(north.context) as conn:
        endpoint = webhook_endpoints.create(
            conn,
            north.context,
            webhook_endpoints.NewEndpoint(new_id(), "https://example.com/h", None, ["job.succeeded"], "v1.k.s"),
        )
        event_id = outbox.add(conn, north.context, event_type="job.succeeded", subject_id=uuid.uuid4(), payload={})
    with begin() as conn:
        found = outbox.pending(conn)
    assert [e.id for e in found] == [event_id]
    tenant = TenantContext(north.id)
    with begin(tenant) as conn:
        assert outbox.take(conn, tenant, event_id) is not None
        assert dispatch._fan_out_one(found[0]) == 0  # another transaction holds it: skipped
    assert dispatch._fan_out_one(found[0]) == 1
    assert dispatch._fan_out_one(found[0]) == 0  # dispatched
    with begin(tenant) as conn:
        rows = webhook_deliveries.page(
            conn, tenant, webhook_deliveries.DeliveryFilter(endpoint.id), before=None, limit=5
        )
    assert len(rows) == 1


# -- review cases: fairness, history, keys, unexpected errors -----------------------------


async def test_one_endpoints_backlog_does_not_hide_the_others(client, receiver):
    busy = await register(client, receiver.url)
    other = await register(client, receiver.url)
    for _ in range(30):
        await client.post(f"/v1/webhook-endpoints/{busy['id']}/test", headers=auth_headers())
    await client.post(f"/v1/webhook-endpoints/{other['id']}/test", headers=auth_headers())
    claimed = dispatch.claim(config(per_endpoint=4), 5)
    assert sorted(str(c.endpoint_id) for c in claimed) == sorted([busy["id"]] * 4 + [other["id"]])


async def test_a_tenant_gets_at_most_its_share_of_a_housekeeper(client, receiver, north: Tenant):
    endpoints = [await register(client, receiver.url) for _ in range(3)]
    for endpoint in endpoints:
        await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    cfg = config(concurrency=4)  # a tenant may run 2 at once in one housekeeper
    assert len(dispatch.claim(cfg, 10, Counter({north.id: 1}))) == 1
    assert len(dispatch.claim(cfg, 10)) == 2


async def test_an_endpoint_gets_no_events_from_before_it_existed(client, receiver, test_settings):
    await _succeeded_job(client, test_settings)  # its event waits in the outbox
    await register(client, receiver.url)
    assert dispatch.fan_out() == 0
    assert dispatch.deliver_due(config()) == [] and receiver.received == []


async def test_another_tenants_job_reaches_none_of_my_endpoints(client, receiver, test_settings):
    theirs = await register(client, receiver.url, headers=other_headers())
    await register(client, receiver.url)
    job_id = await _succeeded_job(client, test_settings)  # north's job
    assert dispatch.fan_out() == 1
    dispatch.deliver_due(config())
    assert len(receiver.received) == 1
    listed = await client.get("/v1/webhook-deliveries", headers=other_headers())
    assert listed.json()["data"] == [] and theirs["id"]
    assert json.loads(receiver.received[0].body)["data"]["job"]["id"] == job_id


async def test_a_previous_secret_that_cannot_be_opened_is_left_out(client, receiver):
    endpoint = await register(client, receiver.url)
    rotated = (
        await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/rotate-secret", headers=auth_headers())
    ).json()
    set_endpoint(endpoint["id"], previous_secret="v1.000000000000.c2VhbGVkLXVuZGVyLWEtbG9zdC1rZXk")
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    [outcome] = dispatch.deliver_due(config())
    assert outcome.ok
    assert len(receiver.received[0].headers["webhook-signature"].split(" ")) == 1
    _verified(rotated, receiver.received[0])


async def test_rotating_a_secret_sealed_under_a_lost_key_keeps_no_previous(client, receiver):
    endpoint = await register(client, receiver.url)
    set_endpoint(endpoint["id"], secret="v1.000000000000.c2VhbGVkLXVuZGVyLWEtbG9zdC1rZXk")
    resp = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/rotate-secret", headers=auth_headers())
    assert resp.status_code == 200 and resp.json()["previous_secret_expires_at"] is None
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    assert [o.ok for o in dispatch.deliver_due(config())] == [True]
    _verified(resp.json(), receiver.received[0])


async def test_an_unexpected_error_is_a_failed_attempt_that_spares_the_endpoint(client, receiver, monkeypatch):
    endpoint = await register(client, receiver.url)
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())

    def broken(*args, **kwargs):
        raise UnicodeEncodeError("ascii", "x", 0, 1, "not ascii")

    monkeypatch.setattr(dispatch.egress, "post", broken)
    [outcome] = dispatch.deliver_due(config(schedule=(60.0,)))
    assert (outcome.ok, outcome.error, outcome.retry_in) == (False, "internal_error", 60.0)
    [delivery] = await _deliveries(client)
    assert (delivery["status"], delivery["attempts"], delivery["last_error"]) == ("pending", 1, "internal_error")
    shown = (await client.get(f"/v1/webhook-endpoints/{endpoint['id']}", headers=auth_headers())).json()
    assert shown["failing_since"] is None


async def test_a_new_url_starts_a_clean_record(client, receiver):
    endpoint = await register(client, receiver.url)
    set_endpoint(endpoint["id"], failing_since=datetime.now(UTC) - timedelta(days=2))
    resp = await client.patch(
        f"/v1/webhook-endpoints/{endpoint['id']}", json={"url": receiver.url + "/v2"}, headers=auth_headers()
    )
    assert resp.json()["failing_since"] is None


async def test_event_timestamps_have_milliseconds(client, receiver):
    endpoint = await register(client, receiver.url)
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    dispatch.deliver_due(config())
    body = _verified(endpoint, receiver.received[0])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", body["timestamp"])
