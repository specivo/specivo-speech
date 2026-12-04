"""The 0.1.0 realtime routes under ``/api/v1/recognize``, deprecated in 0.2.0.

They keep their 0.1.0 answers (the old error body and codes, unknown query parameters
ignored) and add ``Deprecation`` and a ``Link`` to the successor.
"""

from __future__ import annotations

from specivo_speech.core import keys
from specivo_speech.realtime.http import DEPRECATED_SINCE
from tests.conftest import Tenant
from tests.test_realtime import LEGACY_URL, _assert_error, _client, _h, _make, _restrict, _wav, create_key


def _assert_legacy_error(resp, status: int, code: str) -> None:
    _assert_error(resp, status, code)
    assert set(resp.json()) == {"error", "request_id"}
    assert set(resp.json()["error"]) == {"code", "message"}
    assert resp.headers["Deprecation"] == DEPRECATED_SINCE


async def test_recognize_answers_as_in_0_1_0_with_deprecation_headers(db, north: Tenant):
    key = create_key(north, "phone", ["recognize"])
    app, _ = _make(db)
    async with _client(app) as c:
        resp = await c.post(f"{LEGACY_URL}?unknown=1", content=_wav(), headers=_h(key))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["model"] == "gigaam-v4-ctc" and body["text"] == "Find notes." and "words" not in body
    assert resp.headers["Deprecation"] == DEPRECATED_SINCE
    assert resp.headers["Link"] == '</v1/recognize>; rel="successor-version"'


async def test_errors_keep_the_0_1_0_body_and_codes(db, north: Tenant):
    key = create_key(north, "phone", ["recognize"])
    batch = create_key(north, "uploader", ["batch"])
    app, _ = _make(db)
    async with _client(app) as c:
        _assert_legacy_error(
            await c.post(LEGACY_URL, content=_wav(), headers=_h(keys.generate_key())), 401, "unauthorized"
        )
        _assert_legacy_error(await c.post(LEGACY_URL, content=_wav(), headers=_h(batch)), 403, "forbidden")
        _assert_legacy_error(
            await c.post(f"{LEGACY_URL}?model=nope", content=_wav(), headers=_h(key)), 422, "invalid_params"
        )
        _assert_legacy_error(
            await c.post(f"{LEGACY_URL}?language=th", content=_wav(), headers=_h(key)), 422, "invalid_params"
        )
        _assert_legacy_error(
            await c.post(f"{LEGACY_URL}?text=fancy", content=_wav(), headers=_h(key)), 422, "invalid_params"
        )
        _assert_legacy_error(
            await c.post(f"{LEGACY_URL}?model=whisper-large-v3", content=_wav(), headers=_h(key)),
            409,
            "model_not_loaded",
        )
        _assert_legacy_error(await c.post(LEGACY_URL, content=b"not audio", headers=_h(key)), 400, "bad_audio")
        _restrict(key, allowed_cidrs=["192.0.2.0/24"])
        _assert_legacy_error(await c.post(LEGACY_URL, content=_wav(), headers=_h(key)), 403, "address_not_allowed")


async def test_health_and_status(db, north: Tenant):
    key = create_key(north, "phone", ["recognize"])
    batch = create_key(north, "uploader", ["batch"])
    admin = create_key(north, "operator", ["admin"])
    app, service = _make(db, ready=False)
    service.load_error = "RuntimeError: weights missing at a private path"
    async with _client(app) as c:
        loading = await c.get(f"{LEGACY_URL}/health")
        service.mark_ready()
        service.load_error = None
        health = await c.get(f"{LEGACY_URL}/health")
        _assert_legacy_error(await c.get(f"{LEGACY_URL}/status"), 401, "unauthorized")
        _assert_legacy_error(await c.get(f"{LEGACY_URL}/status", headers=_h(batch)), 403, "forbidden")
        status = await c.get(f"{LEGACY_URL}/status", headers=_h(key))
        assert (await c.get(f"{LEGACY_URL}/status", headers=_h(admin))).status_code == 200
    _assert_legacy_error(loading, 503, "not_ready")
    assert "private path" not in loading.text
    assert health.status_code == 200 and health.json() == {"status": "ok"}
    assert health.headers["Link"] == '</readyz>; rel="successor-version"'
    body = status.json()
    assert body["status"] == "ready" and body["models"] == ["gigaam-v4-ctc"]
    assert body["waiting"] == 0 and body["load_error"] is None and isinstance(body["idle_secs"], int)


async def test_status_shows_worker_internals_only_to_an_operator(db, north: Tenant):
    key = create_key(north, "phone", ["recognize"])
    operator = create_key(north, "ops", ["recognize", "operator"])
    app, service = _make(db, ready=False)
    service.load_error = "RuntimeError: weights missing at a private path"
    async with _client(app) as c:
        tenant_view = (await c.get(f"{LEGACY_URL}/status", headers=_h(key))).json()
        operator_view = (await c.get(f"{LEGACY_URL}/status", headers=_h(operator))).json()
    assert tenant_view["load_error"] is None and tenant_view["idle_secs"] == 0
    assert operator_view["load_error"] == "RuntimeError: weights missing at a private path"
