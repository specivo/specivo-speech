"""Webhook follow-ups of 0.3.0: a job's own endpoint and the tenant's default, the per-tenant
egress allowance, the limit of `test` and `redeliver`, the locked endpoint cap, revoking the
previous secret, and the retention events (`file.expiring`, `file.deleted`, `job.deleted`)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from specivo_speech.api.main import app
from specivo_speech.core.settings import get_settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import clock, deletions, outbox
from specivo_speech.store.repos.expiry import GoneJob
from specivo_speech.store.tables import audit_log, files, outbox_events, tenants
from specivo_speech.webhooks import dispatch, signing
from specivo_speech.webhooks.egress import EgressPolicy, intersect, parse_networks
from tests import helpers, v1
from tests.conftest import Tenant, auth_headers
from tests.webhook_receiver import Receiver, running_receiver
from tests.webhooks_kit import LOOPBACK, config, local_settings, register

RECEIVER = "http://127.0.0.1:9/hooks"  # loopback is allowed in these settings; nothing listens


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


def _second_receiver_url(receiver: Receiver) -> str:
    """Another URL of the same receiver: two endpoints, told apart by path."""
    return receiver.url.replace("/hooks/speech", "/hooks/other")


async def _succeeded_job(client: AsyncClient, test_settings, **options: Any) -> str:
    job = await v1.create_job(client, **options)
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    return job["id"]


def _delivered(receiver: Receiver) -> list[tuple[str, dict[str, Any]]]:
    dispatch.fan_out()
    dispatch.deliver_due(config())
    return [(r.path, json.loads(r.body)) for r in receiver.received]


def _set_tenant_policy(tenant_id: uuid.UUID, policy: dict[str, Any]) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(update(tenants).where(tenants.c.id == tenant_id).values(policy=policy))


# -- a job's endpoint and the tenant's default ------------------------------------------


async def test_without_a_default_every_endpoint_gets_the_event(client, receiver, test_settings):
    await register(client, receiver.url)
    await register(client, _second_receiver_url(receiver))
    await _succeeded_job(client, test_settings)
    assert sorted(path for path, _ in _delivered(receiver)) == ["/hooks/other", "/hooks/speech"]


async def test_the_default_endpoint_gets_the_events_of_jobs_that_name_none(client, receiver, test_settings):
    first = await register(client, receiver.url)
    resp = await client.post(
        "/v1/webhook-endpoints",
        json={"url": _second_receiver_url(receiver), "events": ["job.succeeded"], "default": True},
        headers=auth_headers(),
    )
    assert resp.status_code == 201 and resp.json()["default"] is True
    assert (await client.get(f"/v1/webhook-endpoints/{first['id']}", headers=auth_headers())).json()["default"] is False
    await _succeeded_job(client, test_settings)
    assert [path for path, _ in _delivered(receiver)] == ["/hooks/other"]


async def test_a_job_that_names_an_endpoint_goes_there_alone(client, receiver, test_settings):
    named = await register(client, receiver.url)
    await register(client, _second_receiver_url(receiver))
    default = await client.post(
        "/v1/webhook-endpoints",
        json={"url": RECEIVER, "events": ["job.succeeded"], "default": True},
        headers=auth_headers(),
    )
    assert default.status_code == 201
    job_id = await _succeeded_job(client, test_settings, webhook_endpoint_id=named["id"])
    shown = (await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())).json()
    assert shown["webhook_endpoint_id"] == named["id"]
    [(path, body)] = _delivered(receiver)
    assert path == "/hooks/speech" and body["data"]["job"]["webhook_endpoint_id"] == named["id"]


async def test_a_job_deleted_before_fan_out_still_goes_to_its_endpoint(client, receiver, test_settings):
    named = await register(client, receiver.url)
    await register(client, _second_receiver_url(receiver))
    job_id = await _succeeded_job(client, test_settings, webhook_endpoint_id=named["id"])
    assert (await client.delete(f"/v1/jobs/{job_id}", headers=auth_headers())).status_code in (200, 204)
    [(path, body)] = _delivered(receiver)
    assert path == "/hooks/speech" and body["data"]["job"] == {"id": job_id, "status": "succeeded"}


async def test_a_file_deleted_by_a_job_goes_to_the_jobs_endpoint(client, receiver, north: Tenant):
    named = await register(client, receiver.url, events=["file.deleted"])
    await register(client, _second_receiver_url(receiver), events=["file.deleted"])
    source = await v1.upload(client)
    resp = await v1.transcribe(client, source["id"], webhook_endpoint_id=named["id"])
    assert resp.status_code == 202, resp.text
    tenant = TenantContext(north.id)
    with begin(tenant) as conn:
        asked = deletions.Asked("retention", job_id=uuid.UUID(resp.json()["id"]))
        deletions.delete_files(conn, tenant, [uuid.UUID(source["id"])], asked)
    [(path, body)] = _delivered(receiver)
    assert path == "/hooks/speech" and body["data"]["file"]["id"] == source["id"]
    # A deletion no job did goes to every subscribed endpoint.
    receiver.received.clear()
    other = await v1.upload(client)
    assert (await client.delete(f"/v1/files/{other['id']}", headers=auth_headers())).status_code in (200, 204)
    assert sorted(path for path, _ in _delivered(receiver)) == ["/hooks/other", "/hooks/speech"]


async def test_a_job_naming_a_deleted_endpoint_sends_nothing(client, receiver, test_settings):
    named = await register(client, receiver.url)
    await register(client, _second_receiver_url(receiver))
    job = await v1.create_job(client, webhook_endpoint_id=named["id"])
    assert (await client.delete(f"/v1/webhook-endpoints/{named['id']}", headers=auth_headers())).status_code == 204
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    assert job["webhook_endpoint_id"] == named["id"]
    assert _delivered(receiver) == []


async def test_a_job_naming_an_unknown_endpoint_is_refused(client):
    file = await v1.upload(client)
    resp = await v1.transcribe(client, file["id"], webhook_endpoint_id=str(uuid.uuid4()))
    assert v1.field_codes(resp) == [("body", "webhook_endpoint_id", "invalid_value")]
    other = await register(client, RECEIVER, headers=helpers_other_headers())
    resp = await v1.transcribe(client, file["id"], webhook_endpoint_id=other["id"])  # another tenant's
    assert v1.field_codes(resp) == [("body", "webhook_endpoint_id", "invalid_value")]


def helpers_other_headers() -> dict[str, str]:
    from tests.conftest import other_headers

    return other_headers()


async def test_patch_moves_the_default_and_refuses_null(client):
    first = await register(client, RECEIVER)
    second = await register(client, RECEIVER)
    for endpoint in (first, second):
        resp = await client.patch(
            f"/v1/webhook-endpoints/{endpoint['id']}", json={"default": True}, headers=auth_headers()
        )
        assert resp.status_code == 200 and resp.json()["default"] is True
    listed = (await client.get("/v1/webhook-endpoints", headers=auth_headers())).json()["data"]
    assert {e["id"]: e["default"] for e in listed} == {first["id"]: False, second["id"]: True}
    resp = await client.patch(f"/v1/webhook-endpoints/{second['id']}", json={"default": None}, headers=auth_headers())
    assert v1.field_codes(resp) == [("body", "default", "invalid_value")]
    missing = await client.patch(
        f"/v1/webhook-endpoints/{uuid.uuid4()}", json={"default": True}, headers=auth_headers()
    )
    assert missing.status_code == 404
    listed = (await client.get("/v1/webhook-endpoints", headers=auth_headers())).json()["data"]
    assert [e["id"] for e in listed if e["default"]] == [second["id"]]  # a 404 changed nothing


async def test_a_default_without_the_type_does_not_swallow_it(client, receiver, north: Tenant):
    from specivo_speech.housekeeper import notices

    await client.post(
        "/v1/webhook-endpoints",
        json={"url": receiver.url, "events": ["job.succeeded"], "default": True},
        headers=auth_headers(),
    )
    await register(client, _second_receiver_url(receiver), events=["file.expiring"])
    file = await v1.upload(client)
    with guard.unguarded(), begin() as conn:
        soon = clock.now(conn) + timedelta(hours=1)
        conn.execute(update(files).where(files.c.id == uuid.UUID(file["id"])).values(expires_at=soon))
    assert notices.notify_expiring(24 * 3600, 50, lambda: False) == (1, 0)
    [(path, body)] = _delivered(receiver)
    assert path == "/hooks/other" and body["type"] == "file.expiring"


async def test_a_disabled_default_takes_the_events_with_it(client, receiver, test_settings):
    default = await client.post(
        "/v1/webhook-endpoints",
        json={"url": receiver.url, "events": ["job.succeeded"], "default": True},
        headers=auth_headers(),
    )
    await register(client, _second_receiver_url(receiver))
    await client.patch(f"/v1/webhook-endpoints/{default.json()['id']}", json={"enabled": False}, headers=auth_headers())
    await _succeeded_job(client, test_settings)
    assert _delivered(receiver) == []  # never falls back to the others


# -- the endpoint cap -------------------------------------------------------------------


async def test_concurrent_creates_never_pass_the_cap(client, tmp_path):
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_max_endpoints_per_tenant=2)
    body = {"url": RECEIVER, "events": ["job.failed"]}
    answers = await asyncio.gather(
        *(client.post("/v1/webhook-endpoints", json=body, headers=auth_headers()) for _ in range(6))
    )
    assert sorted(a.status_code for a in answers) == [201, 201, 409, 409, 409, 409]
    assert len((await client.get("/v1/webhook-endpoints", headers=auth_headers())).json()["data"]) == 2


async def test_concurrent_defaults_leave_one(client):
    body = {"url": RECEIVER, "events": ["job.failed"], "default": True}
    answers = await asyncio.gather(
        *(client.post("/v1/webhook-endpoints", json=body, headers=auth_headers()) for _ in range(4))
    )
    assert all(a.status_code == 201 for a in answers)
    listed = (await client.get("/v1/webhook-endpoints", headers=auth_headers())).json()["data"]
    assert sum(e["default"] for e in listed) == 1


# -- revoking the previous secret -------------------------------------------------------


async def test_rotation_can_revoke_the_previous_secret_at_once(client, receiver):
    endpoint = await register(client, receiver.url)
    resp = await client.post(
        f"/v1/webhook-endpoints/{endpoint['id']}/rotate-secret",
        json={"revoke_previous": True},
        headers=auth_headers(),
    )
    assert resp.status_code == 200 and resp.json()["previous_secret_expires_at"] is None
    new_secret = resp.json()["secret"]
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    dispatch.deliver_due(config())
    [request] = receiver.received
    assert len(request.headers["webhook-signature"].split()) == 1
    signing.verify(new_secret, request.body, request.headers, now=int(time.time()))
    with pytest.raises(signing.InvalidSignature):
        signing.verify(endpoint["secret"], request.body, request.headers, now=int(time.time()))


async def test_the_previous_secret_can_be_revoked_after_a_rotation(client, receiver):
    endpoint = await register(client, receiver.url)
    rotated = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/rotate-secret", headers=auth_headers())
    assert rotated.json()["previous_secret_expires_at"] is not None
    resp = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/revoke-previous-secret", headers=auth_headers())
    assert resp.status_code == 200 and resp.json()["previous_secret_expires_at"] is None
    assert "secret" not in resp.json()
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    dispatch.deliver_due(config())
    assert len(receiver.received[0].headers["webhook-signature"].split()) == 1
    missing = await client.post(f"/v1/webhook-endpoints/{uuid.uuid4()}/revoke-previous-secret", headers=auth_headers())
    assert missing.status_code == 404
    again = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/revoke-previous-secret", headers=auth_headers())
    assert again.status_code == 200 and again.json()["updated_at"] == resp.json()["updated_at"]  # nothing to revoke
    with guard.unguarded(), begin() as conn:
        revoked = conn.execute(
            select(audit_log.c.target_id).where(audit_log.c.action == "webhook_endpoint.previous_secret_revoked")
        ).scalars()
        assert list(revoked) == [endpoint["id"]]  # one row: the no-op wrote none


async def test_rotation_with_an_empty_body_keeps_the_previous_secret(client):
    endpoint = await register(client, RECEIVER)
    resp = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/rotate-secret", json={}, headers=auth_headers())
    assert resp.status_code == 200 and resp.json()["previous_secret_expires_at"] is not None
    resp = await client.post(
        f"/v1/webhook-endpoints/{endpoint['id']}/rotate-secret", json={"keep": 1}, headers=auth_headers()
    )
    assert ("body", "keep", "unknown_field") in v1.field_codes(resp)


# -- the limit of test and redeliver ----------------------------------------------------


async def test_test_and_redeliver_share_a_tighter_limit(client, tmp_path):
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_sends_per_minute=2)
    endpoint = await register(client, RECEIVER)
    first = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    assert first.status_code == 202
    assert '"webhook_sends";q=2;w=60' in first.headers["ratelimit-policy"]
    assert '"webhook_sends";r=1' in first.headers["ratelimit"]
    dispatch.deliver_due(config(schedule=()))  # nothing listens: the ping fails for good
    redelivered = await client.post(f"/v1/webhook-deliveries/{first.json()['id']}/redeliver", headers=auth_headers())
    assert redelivered.status_code == 202
    third = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    assert v1.error(third, 429)["code"] == "rate_limited"
    assert int(third.headers["retry-after"]) >= 1 and '"webhook_sends";r=0' in third.headers["ratelimit"]
    # the other routes are not limited by it
    assert (await client.get("/v1/webhook-endpoints", headers=auth_headers())).status_code == 200


async def test_the_limit_is_per_tenant_and_can_be_off(client, tmp_path):
    from tests.conftest import other_headers

    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_sends_per_minute=1)
    mine = await register(client, RECEIVER)
    theirs = await register(client, RECEIVER, headers=other_headers())
    assert (await client.post(f"/v1/webhook-endpoints/{mine['id']}/test", headers=auth_headers())).status_code == 202
    resp = await client.post(f"/v1/webhook-endpoints/{theirs['id']}/test", headers=other_headers())
    assert resp.status_code == 202
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_sends_per_minute=0)
    for _ in range(3):
        resp = await client.post(f"/v1/webhook-endpoints/{mine['id']}/test", headers=auth_headers())
        assert resp.status_code == 202 and "webhook_sends" not in resp.headers.get("ratelimit-policy", "")


# -- the per-tenant egress allowance ----------------------------------------------------


def _nets(*cidrs: str) -> tuple[Any, ...]:
    return tuple(ipaddress.ip_network(c) for c in cidrs)


def test_a_tenants_allowance_only_narrows_the_deployments():
    deployment = EgressPolicy(allow=_nets("10.0.0.0/8", "127.0.0.0/8"), http_loopback=True)
    assert deployment.for_tenant(None).allow == deployment.allow  # EGRESS_TENANT_DEFAULT=inherit
    assert deployment.for_tenant({}).allow == deployment.allow
    assert deployment.for_tenant({"egress_allow_cidrs": []}).allow == ()
    narrowed = deployment.for_tenant({"egress_allow_cidrs": ["10.20.0.0/24"]})
    assert narrowed.allow == _nets("10.20.0.0/24") and narrowed.http_loopback
    # wider than the deployment's: cut down to it; outside it: nothing
    assert deployment.for_tenant({"egress_allow_cidrs": ["0.0.0.0/0"]}).allow == deployment.allow
    assert deployment.for_tenant({"egress_allow_cidrs": ["192.168.0.0/16"]}).allow == ()
    assert deployment.for_tenant({"egress_allow_cidrs": ["not a network"]}).allow == ()
    assert deployment.for_tenant({"egress_allow_cidrs": "10.0.0.0/8"}).allow == ()
    assert deployment.for_tenant({"egress_allow_cidrs": [None, 10]}).allow == ()
    assert deployment.for_tenant(["not", "an", "object"]).allow == deployment.allow  # ty: ignore[invalid-argument-type]
    strict = EgressPolicy(allow=_nets("10.0.0.0/8"), tenant_inherits=False)
    assert strict.for_tenant(None).allow == () and strict.for_tenant({"egress_allow_cidrs": ["10.1.0.0/16"]}).allow
    assert intersect(_nets("::1/128"), _nets("127.0.0.0/8")) == ()
    assert parse_networks(["10.0.0.5/8"]) == _nets("10.0.0.0/8")


def test_egress_tenant_default_none_from_settings(tmp_path):
    settings = local_settings(tmp_path, egress_tenant_default="none")
    assert EgressPolicy.from_settings(settings).for_tenant(None).allow == ()


async def test_registration_uses_the_tenants_allowance(client, north: Tenant):
    _set_tenant_policy(north.id, {"egress_allow_cidrs": []})
    resp = await client.post(
        "/v1/webhook-endpoints", json={"url": RECEIVER, "events": ["job.succeeded"]}, headers=auth_headers()
    )
    assert v1.field_codes(resp) == [("body", "url", "invalid_value")]
    _set_tenant_policy(north.id, {"egress_allow_cidrs": ["127.0.0.1/32"]})
    await register(client, RECEIVER)


async def test_delivery_uses_the_tenants_allowance(client, receiver, north: Tenant):
    endpoint = await register(client, receiver.url)
    _set_tenant_policy(north.id, {"egress_allow_cidrs": ["10.0.0.0/8"]})
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    [outcome] = dispatch.deliver_due(config(schedule=()))
    assert (outcome.ok, outcome.error) == (False, "address_not_allowed")
    assert receiver.received == []
    _set_tenant_policy(north.id, {})
    await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    assert [o.ok for o in dispatch.deliver_due(config(policy=LOOPBACK))] == [True]


def test_tenants_set_egress_allow(db, monkeypatch, capsys):
    from specivo_speech.cli.keys import tenants_main
    from tests.test_audit_log import audit_rows

    monkeypatch.setenv("EGRESS_ALLOW_CIDRS", "10.0.0.0/8,192.0.2.0/24")
    assert tenants_main(["create", "lake"]) == 0
    assert tenants_main(["set", "lake", "--egress-allow", "10.20.0.0/24, 192.0.2.7/32"]) == 0
    assert tenants_main(["set", "lake", "--egress-allow", "172.16.0.0/12"]) == 1  # outside the deployment's
    assert tenants_main(["set", "lake", "--egress-allow", "10.0.0.0/7"]) == 1  # wider than it
    assert tenants_main(["set", "lake", "--egress-allow", "nonsense"]) == 1
    capsys.readouterr()
    assert tenants_main(["quotas", "lake"]) == 0
    assert "egress_allow_cidrs           10.20.0.0/24,192.0.2.7/32" in capsys.readouterr().out
    assert tenants_main(["set", "lake", "--egress-allow", "none"]) == 0
    assert tenants_main(["quotas", "lake"]) == 0
    assert "egress_allow_cidrs           none" in capsys.readouterr().out
    assert tenants_main(["set", "lake", "--egress-allow", "default"]) == 0
    with guard.unguarded(), begin() as conn:
        assert conn.execute(select(tenants.c.policy).where(tenants.c.name == "lake")).scalar_one() == {}
    changed = [r.details for r in audit_rows("tenant.settings_changed")]
    assert [d["egress_allow_cidrs"] for d in changed] == [["10.20.0.0/24", "192.0.2.7/32"], [], "default"]


# -- retention events -------------------------------------------------------------------


def _events(event_type: str) -> list[dict[str, Any]]:
    with guard.unguarded(), begin() as conn:
        rows = conn.execute(
            select(outbox_events).where(outbox_events.c.type == event_type).order_by(outbox_events.c.id)
        )
        return [dict(r._mapping) for r in rows]


async def test_deleting_a_file_sends_file_deleted_without_content(client, receiver):
    endpoint = await register(client, receiver.url, events=["file.deleted"])
    file = await v1.upload(client, client_ref="ref-4821", metadata=json.dumps({"purpose": "weekly sync"}))
    assert (await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())).status_code in (200, 204)
    [(_, body)] = _delivered(receiver)
    signing.verify(endpoint["secret"], receiver.received[0].body, receiver.received[0].headers, now=int(time.time()))
    assert body["type"] == "file.deleted" and set(body["data"]) == {"file"}
    data = body["data"]["file"]
    assert set(data) == {"id", "cause", "deleted_at", "receipt_id"}
    assert (data["id"], data["cause"]) == (file["id"], "api") and data["deleted_at"].endswith("Z")
    sent = receiver.received[0].body.decode()
    assert "lesson" not in sent and "ref-4821" not in sent and "weekly" not in sent
    [delivery] = (
        await client.get("/v1/webhook-deliveries", params={"file_id": file["id"]}, headers=auth_headers())
    ).json()["data"]
    assert (delivery["file_id"], delivery["job_id"], delivery["event_type"]) == (file["id"], None, "file.deleted")
    both = await client.get(
        "/v1/webhook-deliveries", params={"file_id": file["id"], "job_id": file["id"]}, headers=auth_headers()
    )
    assert v1.error(both, 400)["code"] == "bad_request"


async def test_deleting_a_job_sends_job_deleted_to_its_endpoint(client, receiver, test_settings):
    named = await register(client, receiver.url, events=["job.deleted"])
    await register(client, _second_receiver_url(receiver), events=["job.deleted"])
    job_id = await _succeeded_job(client, test_settings, webhook_endpoint_id=named["id"])
    assert (await client.delete(f"/v1/jobs/{job_id}", headers=auth_headers())).status_code in (200, 204)
    [(path, body)] = _delivered(receiver)
    assert path == "/hooks/speech" and body["type"] == "job.deleted"
    assert body["data"]["job"]["id"] == job_id and body["data"]["job"]["cause"] == "api"
    assert body["data"]["job"]["receipt_id"] is not None  # no outputs went with it: the job's own receipt


def test_the_cli_policy_key_is_the_egress_key():
    from specivo_speech.cli.keys import EGRESS_KEY
    from specivo_speech.webhooks.egress import TENANT_POLICY_KEY

    assert EGRESS_KEY == TENANT_POLICY_KEY


def test_expired_job_records_send_job_deleted(north: Tenant):
    tenant = TenantContext(north.id)
    endpoint_id, job_id = uuid.uuid4(), uuid.uuid4()
    with begin(tenant) as conn:
        receipt = deletions.record_jobs(conn, tenant, [GoneJob(job_id, endpoint_id)], deletions.Asked("expiry"))
    [event] = _events("job.deleted")
    assert event["endpoint_id"] == endpoint_id and event["subject_id"] == job_id
    assert event["payload"]["job"] == {
        "id": str(job_id),
        "cause": "expiry",
        "deleted_at": event["payload"]["job"]["deleted_at"],
        "receipt_id": str(receipt),
    }


async def test_files_about_to_expire_send_file_expiring_once(client, receiver, north: Tenant):
    from specivo_speech.housekeeper import notices

    await register(client, receiver.url, events=["file.expiring"])
    soon, later, kept = [await v1.upload(client) for _ in range(3)]
    with guard.unguarded(), begin() as conn:
        now = clock.now(conn)
        for file, delta in ((soon, timedelta(hours=2)), (later, timedelta(days=3)), (kept, None)):
            when = now + delta if delta else None
            conn.execute(update(files).where(files.c.id == uuid.UUID(file["id"])).values(expires_at=when))

    assert notices.notify_expiring(24 * 3600, 50, lambda: False) == (1, 0)
    assert notices.notify_expiring(24 * 3600, 50, lambda: False) == (0, 0)  # once per expiry
    [(_, body)] = _delivered(receiver)
    assert body["type"] == "file.expiring" and body["data"] == {
        "file": {"id": soon["id"], "expires_at": body["data"]["file"]["expires_at"]}
    }
    with guard.unguarded(), begin() as conn:  # the expiry moves later: a new notice
        conn.execute(
            update(files).where(files.c.id == uuid.UUID(soon["id"])).values(expires_at=now + timedelta(hours=5))
        )
    assert notices.notify_expiring(24 * 3600, 50, lambda: False) == (1, 0)
    assert notices.notify_expiring(0, 50, lambda: False) == (0, 0)


async def test_no_notices_without_a_subscribed_endpoint(client):
    from specivo_speech.housekeeper import notices

    await register(client, RECEIVER, events=["file.deleted"])
    file = await v1.upload(client)
    with guard.unguarded(), begin() as conn:
        soon = clock.now(conn) + timedelta(hours=1)
        conn.execute(update(files).where(files.c.id == uuid.UUID(file["id"])).values(expires_at=soon))
    assert notices.notify_expiring(24 * 3600, 50, lambda: False) == (0, 0)
    assert _events("file.expiring") == []


def test_outbox_write_keeps_the_endpoint(north: Tenant):
    tenant = TenantContext(north.id)
    endpoint_id = uuid.uuid4()
    with begin(tenant) as conn:
        outbox.write(conn, tenant, outbox.NewEvent("job.deleted", None, {"job": {}}, endpoint_id))
    assert _events("job.deleted")[0]["endpoint_id"] == endpoint_id
