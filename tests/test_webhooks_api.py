"""``/v1/webhook-endpoints`` and ``/v1/webhook-deliveries``: secrets, checks, scopes, tenants."""

from __future__ import annotations

import base64
import uuid

import pytest
from sqlalchemy import select

from specivo_speech.api.main import app
from specivo_speech.core.settings import get_settings
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.tables import webhook_endpoints
from tests import v1
from tests.conftest import Tenant, auth_headers, other_headers, store_key
from tests.webhooks_kit import local_settings, register

RECEIVER = "http://127.0.0.1:9/hooks"  # loopback is allowed in these settings; nothing listens


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


def _sealed_secrets() -> list[str]:
    with guard.unguarded(), begin() as conn:
        return [r.secret for r in conn.execute(select(webhook_endpoints.c.secret))]


async def test_the_secret_is_shown_once_and_stored_sealed(client):
    created = await register(client, RECEIVER, events=["job.succeeded"])
    assert created["secret"].startswith("whsec_") and created["enabled"] is True
    assert created["events"] == ["job.succeeded"] and created["disabled_reason"] is None
    raw = base64.b64decode(created["secret"].removeprefix("whsec_"))
    [sealed] = _sealed_secrets()
    assert sealed.startswith("v1.") and created["secret"] not in sealed
    assert base64.b64encode(raw).decode() not in sealed and raw.hex() not in sealed

    shown = await client.get(f"/v1/webhook-endpoints/{created['id']}", headers=auth_headers())
    listed = await client.get("/v1/webhook-endpoints", headers=auth_headers())
    for text in (shown.text, listed.text):
        assert 'secret"' not in text and created["secret"] not in text and sealed not in text
    assert [e["id"] for e in listed.json()["data"]] == [created["id"]]


async def test_create_answers_201_with_a_location(client):
    resp = await client.post(
        "/v1/webhook-endpoints",
        json={"url": RECEIVER, "events": ["job.failed"], "description": "Weekly sync"},
        headers=auth_headers(),
    )
    assert resp.status_code == 201
    assert resp.headers["location"] == f"/v1/webhook-endpoints/{resp.json()['id']}"
    assert resp.json()["description"] == "Weekly sync"


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hooks",  # plain http to a public host
        "https://10.0.0.1/hooks",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::ffff:192.168.0.1]/",
        "https://user:secret@example.com/",
        "ftp://example.com/",
        "https://exa mple.com/",
    ],
)
async def test_urls_the_deployment_does_not_call_are_refused(client, url):
    resp = await client.post(
        "/v1/webhook-endpoints", json={"url": url, "events": ["job.succeeded"]}, headers=auth_headers()
    )
    assert v1.field_codes(resp) == [("body", "url", "invalid_value")]
    assert url not in resp.text


async def test_loopback_is_refused_without_the_deployments_allowance(client, tmp_path):
    from tests.conftest import get_test_settings

    app.dependency_overrides[get_settings] = lambda: get_test_settings(tmp_path)
    resp = await client.post(
        "/v1/webhook-endpoints",
        json={"url": "https://127.0.0.1/h", "events": ["job.succeeded"]},
        headers=auth_headers(),
    )
    assert v1.field_codes(resp) == [("body", "url", "invalid_value")]
    resp = await client.post(
        "/v1/webhook-endpoints", json={"url": RECEIVER, "events": ["job.succeeded"]}, headers=auth_headers()
    )
    assert v1.field_codes(resp) == [("body", "url", "invalid_value")]


@pytest.mark.parametrize(
    "events",
    [[], ["job.started"], ["job.succeeded", "job.succeeded"], ["ping"], "job.succeeded"],
)
async def test_events_are_checked(client, events):
    resp = await client.post("/v1/webhook-endpoints", json={"url": RECEIVER, "events": events}, headers=auth_headers())
    assert v1.error(resp, 422)["code"] == "invalid_params"


async def test_unknown_fields_are_refused(client):
    resp = await client.post(
        "/v1/webhook-endpoints",
        json={"url": RECEIVER, "events": ["job.succeeded"], "secret": "whsec_mine"},
        headers=auth_headers(),
    )
    assert ("body", "secret", "unknown_field") in v1.field_codes(resp)


async def test_a_tenant_has_a_limited_number_of_endpoints(client, tmp_path):
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_max_endpoints_per_tenant=2)
    await register(client, RECEIVER)
    await register(client, RECEIVER)
    resp = await client.post(
        "/v1/webhook-endpoints", json={"url": RECEIVER, "events": ["job.failed"]}, headers=auth_headers()
    )
    assert v1.error(resp, 409)["code"] == "webhook_endpoint_limit"
    await register(client, RECEIVER, headers=other_headers())  # per tenant


async def test_without_a_secret_key_webhooks_are_unavailable(client, tmp_path):
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, speech_secret_key=None)
    resp = await client.post(
        "/v1/webhook-endpoints", json={"url": RECEIVER, "events": ["job.failed"]}, headers=auth_headers()
    )
    assert v1.error(resp, 503)["code"] == "webhooks_unavailable"
    assert int(resp.headers["retry-after"]) > 0


async def test_patch_changes_disables_and_enables(client):
    created = await register(client, RECEIVER)
    path = f"/v1/webhook-endpoints/{created['id']}"
    resp = await client.patch(path, json={"events": ["job.failed"], "description": "Lessons"}, headers=auth_headers())
    assert (resp.json()["events"], resp.json()["description"]) == (["job.failed"], "Lessons")
    resp = await client.patch(path, json={"description": None}, headers=auth_headers())
    assert resp.json()["description"] is None
    resp = await client.patch(path, json={"enabled": False}, headers=auth_headers())
    assert (resp.json()["enabled"], resp.json()["disabled_reason"]) == (False, "api")
    resp = await client.post(f"{path}/test", headers=auth_headers())
    assert v1.error(resp, 409)["code"] == "webhook_endpoint_disabled"
    resp = await client.patch(path, json={"enabled": True}, headers=auth_headers())
    assert (resp.json()["enabled"], resp.json()["disabled_reason"]) == (True, None)
    resp = await client.patch(path, json={"url": "https://10.1.2.3/h"}, headers=auth_headers())
    assert v1.field_codes(resp) == [("body", "url", "invalid_value")]
    resp = await client.patch(path, json={"url": None}, headers=auth_headers())
    assert v1.field_codes(resp) == [("body", "url", "invalid_value")]
    resp = await client.patch(path, json={}, headers=auth_headers())
    assert resp.status_code == 200 and resp.json()["id"] == created["id"]


async def test_delete_removes_the_endpoint_and_its_deliveries(client):
    created = await register(client, RECEIVER)
    path = f"/v1/webhook-endpoints/{created['id']}"
    ping = (await client.post(f"{path}/test", headers=auth_headers())).json()
    assert (await client.delete(path, headers=auth_headers())).status_code == 204
    assert v1.error(await client.get(path, headers=auth_headers()), 404)["code"] == "not_found"
    resp = await client.get(f"/v1/webhook-deliveries/{ping['id']}", headers=auth_headers())
    assert resp.status_code == 404
    assert (await client.delete(path, headers=auth_headers())).status_code == 404


async def test_rotation_shows_a_new_secret_once(client):
    created = await register(client, RECEIVER)
    resp = await client.post(f"/v1/webhook-endpoints/{created['id']}/rotate-secret", headers=auth_headers())
    assert resp.status_code == 200
    rotated = resp.json()
    assert rotated["secret"].startswith("whsec_") and rotated["secret"] != created["secret"]
    assert rotated["previous_secret_expires_at"] is not None
    shown = (await client.get(f"/v1/webhook-endpoints/{created['id']}", headers=auth_headers())).text
    assert rotated["secret"] not in shown and created["secret"] not in shown


async def test_deliveries_list_filters_and_pages(client):
    one = await register(client, RECEIVER)
    two = await register(client, RECEIVER)
    for endpoint in (one, one, two):
        await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    page = (await client.get("/v1/webhook-deliveries", params={"limit": 2}, headers=auth_headers())).json()
    assert len(page["data"]) == 2 and page["next_cursor"]
    rest = (
        await client.get(
            "/v1/webhook-deliveries", params={"limit": 2, "cursor": page["next_cursor"]}, headers=auth_headers()
        )
    ).json()
    assert len(rest["data"]) == 1 and rest["next_cursor"] is None
    ids = [d["id"] for d in page["data"] + rest["data"]]
    assert ids == sorted(ids, reverse=True)
    only_one = (
        await client.get("/v1/webhook-deliveries", params={"endpoint_id": one["id"]}, headers=auth_headers())
    ).json()
    assert {d["endpoint_id"] for d in only_one["data"]} == {one["id"]} and len(only_one["data"]) == 2
    pending = (await client.get("/v1/webhook-deliveries", params={"status": "pending"}, headers=auth_headers())).json()
    assert len(pending["data"]) == 3 and all(d["event_type"] == "ping" and d["job_id"] is None for d in pending["data"])
    resp = await client.get("/v1/webhook-deliveries", params={"status": "lost"}, headers=auth_headers())
    assert v1.error(resp, 422)["code"] == "invalid_params"
    resp = await client.get("/v1/webhook-deliveries", params={"colour": "red"}, headers=auth_headers())
    assert ("query", "colour", "unknown_field") in v1.field_codes(resp)


# -- scopes and tenants -----------------------------------------------------------------


async def test_the_webhooks_scope(client, north: Tenant):
    batch_key = "ssk_" + "north-batch-only-key-for-webhook-tests-01"
    hooks_key = "ssk_" + "north-webhooks-only-key-for-webhook-test1"
    store_key(north, batch_key, ["batch"], name="batch-only")
    store_key(north, hooks_key, ["webhooks"], name="webhooks-only")
    resp = await client.get("/v1/webhook-endpoints", headers={"Authorization": f"Bearer {batch_key}"})
    error = v1.error(resp, 403)
    assert (error["code"], error["details"]) == ("insufficient_scope", {"required_scope": "webhooks"})
    hooks = {"Authorization": f"Bearer {hooks_key}"}
    assert (await client.get("/v1/webhook-endpoints", headers=hooks)).status_code == 200
    await register(client, RECEIVER, headers=hooks)
    assert (await client.get("/v1/jobs", headers=hooks)).status_code == 403  # webhooks implies nothing else


async def test_another_tenant_sees_and_changes_nothing(client):
    """Every route that takes an id: tenant B on tenant A's ids answers 404, as for an unknown id."""
    created = await register(client, RECEIVER)
    ping = (await client.post(f"/v1/webhook-endpoints/{created['id']}/test", headers=auth_headers())).json()
    endpoint, delivery = f"/v1/webhook-endpoints/{created['id']}", f"/v1/webhook-deliveries/{ping['id']}"
    calls = [
        ("GET", endpoint, None),
        ("PATCH", endpoint, {"enabled": False}),
        ("DELETE", endpoint, None),
        ("POST", f"{endpoint}/rotate-secret", None),
        ("POST", f"{endpoint}/test", None),
        ("GET", delivery, None),
        ("POST", f"{delivery}/redeliver", None),
    ]
    for method, path, body in calls:
        theirs = await client.request(method, path, json=body, headers=other_headers())
        unknown = await client.request(
            method,
            path.replace(created["id"], str(uuid.uuid4())).replace(ping["id"], str(uuid.uuid4())),
            json=body,
            headers=other_headers(),
        )
        assert (theirs.status_code, unknown.status_code) == (404, 404), (method, path)
        assert theirs.json()["error"] == unknown.json()["error"]
    assert (await client.get("/v1/webhook-endpoints", headers=other_headers())).json()["data"] == []
    for query in ({}, {"endpoint_id": created["id"]}):
        listed = await client.get("/v1/webhook-deliveries", params=query, headers=other_headers())
        assert listed.json()["data"] == []
    mine = (await client.get(endpoint, headers=auth_headers())).json()
    assert mine["enabled"] is True and mine["previous_secret_expires_at"] is None
    assert len((await client.get("/v1/webhook-deliveries", headers=auth_headers())).json()["data"]) == 1
