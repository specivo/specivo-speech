"""Fetch by URL: the allow-lists, the checked GET, and the API and housekeeper end to end.

The media server runs on 127.0.0.1; the settings allow loopback (``URL_FETCH_ALLOW_CIDRS`` and
``URL_FETCH_ALLOW_HTTP_LOOPBACK``), as a deployment whose object store is on the same machine
would. Private addresses are refused through a resolver that answers with one.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from specivo_speech.blob.base import TenantBlobs
from specivo_speech.core import url_prefixes
from specivo_speech.core.secrets import SecretBox
from specivo_speech.housekeeper import url_fetch
from specivo_speech.net import egress
from specivo_speech.net.egress import EgressPolicy
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import tenants
from specivo_speech.store.tables import url_fetches
from specivo_speech.store.types import utcnow
from specivo_speech.urlfetch import download
from tests import helpers
from tests.conftest import TEST_SECRET_KEY, Tenant, auth_headers
from tests.webhook_receiver import Receiver, Reply, running_receiver
from tests.webhooks_kit import LOOPBACK, local_settings

# Also run on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = pytest.mark.both_dialects

AUDIO = b"RIFF" + bytes(range(256)) * 64  # synthetic bytes; nothing here decodes them
STRICT = EgressPolicy()


@pytest.fixture
def server() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


def _base(server: Receiver) -> str:
    return f"http://127.0.0.1:{server.port}"


def _rules(allowed: download.Allowed | None = None, policy: EgressPolicy = LOOPBACK, **limits: Any) -> download.Rules:
    values: dict[str, Any] = {"max_bytes": 1 << 20, "timeout_secs": 5.0, "read_timeout_secs": 2.0, **limits}
    return download.Rules(
        allowed=allowed or (lambda _t: True),
        policy=policy,
        limits=download.Limits(**values),
        user_agent="specivo-speech-fetch/test",
    )


def _read_all(body: Any) -> bytes:
    data = bytearray()
    while chunk := body.read(65536):
        data += chunk
    return bytes(data)


# -- prefixes -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "https://media.example.com/in",  # no trailing slash
        "https://media.example.com/in/?sig=1",
        "https://user@media.example.com/in/",
        "ftp://media.example.com/in/",
        "https://media.example.com/in/../out/",
        "https://media.example.com/in;v=1/",
        "https://media.example.com/in/%2525/",
        "http://media.example.com/in/",  # http: only for loopback, with the flag
        "https:///in/",
        "",
    ],
)
def test_bad_prefixes_are_refused(text: str):
    with pytest.raises(ValueError):
        url_prefixes.parse_prefix(text)


def test_a_prefix_matches_by_host_port_and_path():
    prefix = url_prefixes.parse_prefix("https://Media.Example.com/in/")
    assert prefix.text == "https://media.example.com/in/"
    assert prefix.matches("https", "media.example.com", 443, "/in/a.wav?X-Amz-Signature=abc")
    assert not prefix.matches("https", "media.example.com", 8443, "/in/a.wav")
    assert not prefix.matches("https", "media.example.com.evil.test", 443, "/in/a.wav")
    assert not prefix.matches("https", "media.example.com", 443, "/inbox/a.wav")
    assert not prefix.matches("https", "media.example.com", 443, "/in/../private/a.wav")
    assert not prefix.matches("https", "media.example.com", 443, "/in/%2e%2e/private/a.wav")
    assert not prefix.matches("https", "media.example.com", 443, "/in/..%2fprivate")
    assert not prefix.matches("https", "media.example.com", 443, "/in/...")


@pytest.mark.parametrize("path", ["/media/..;/private/x", "/media/%252e%252e/x", "/media/a;b/x", "/media/%2E%2E/x"])
def test_path_tricks_never_match(path: str):
    prefix = url_prefixes.parse_prefix("https://media.example.com/media/")
    assert not prefix.matches("https", "media.example.com", 443, path)


def test_http_prefixes_need_the_flag_and_a_loopback_host():
    with pytest.raises(ValueError):
        url_prefixes.parse_prefix("http://127.0.0.1:9000/in/")
    assert url_prefixes.parse_prefix("http://127.0.0.1:9000/in/", http_loopback=True).port == 9000
    assert url_prefixes.parse_prefix("http://localhost/in/", http_loopback=True).host == "localhost"
    with pytest.raises(ValueError):
        url_prefixes.parse_prefix("http://media.example.com/in/", http_loopback=True)


def test_the_settings_refuse_an_http_prefix_without_the_flag():
    from specivo_speech.core.settings_base import ConfigurationError
    from specivo_speech.core.settings_fetch import UrlFetchSettings

    with pytest.raises(ConfigurationError):
        UrlFetchSettings(URL_FETCH_PREFIXES="http://127.0.0.1:9000/in/")
    on = UrlFetchSettings(URL_FETCH_PREFIXES="http://127.0.0.1:9000/in/", URL_FETCH_ALLOW_HTTP_LOOPBACK="true")
    assert on.url_fetch_prefixes == ("http://127.0.0.1:9000/in/",)


def test_the_fetch_policy_does_not_take_the_webhook_allowance(test_settings):
    hooks_only = test_settings.model_copy(update={"egress_allow_cidrs": ("10.0.0.0/8",), "url_fetch_allow_cidrs": ()})
    policy = url_fetch.fetch_policy(hooks_only)
    assert policy.allow == () and not egress.address_allowed(ipaddress.ip_address("10.1.2.3"), policy)
    assert url_fetch.fetch_policy(test_settings).http_loopback is True


def test_a_tenant_list_narrows_the_deployment_list():
    deployment = ("https://media.example.com/",)
    narrow = url_prefixes.allow_list(deployment, False, {"url_fetch_prefixes": ["https://media.example.com/north/"]})
    assert narrow.allows("https", "media.example.com", 443, "/north/a.wav")
    assert not narrow.allows("https", "media.example.com", 443, "/south/a.wav")
    # A tenant prefix outside the deployment's allows nothing there.
    wider = url_prefixes.allow_list(deployment, False, {"url_fetch_prefixes": ["https://other.example.com/"]})
    assert not wider.allows("https", "other.example.com", 443, "/a.wav")
    # Without its own list: nothing (the default), or the deployment's.
    assert not url_prefixes.allow_list(deployment, False, {}).allows("https", "media.example.com", 443, "/a.wav")
    assert url_prefixes.allow_list(deployment, True, {}).allows("https", "media.example.com", 443, "/a.wav")
    # A malformed stored list allows nothing.
    assert not url_prefixes.allow_list(deployment, True, {"url_fetch_prefixes": "x"}).allows(
        "https", "media.example.com", 443, "/a.wav"
    )


# -- the checked GET ------------------------------------------------------------------


def test_a_presigned_url_on_the_list_is_fetched(server: Receiver):
    server.script = [Reply(200, AUDIO, headers={"Content-Type": "audio/wav"})]
    url = f"{_base(server)}/in/meeting.wav?X-Amz-Signature=0f0f&X-Amz-Expires=600"
    data = download.fetch(url, _rules(), _read_all)
    assert data == AUDIO
    got = server.received[0]
    assert got.path == "/in/meeting.wav?X-Amz-Signature=0f0f&X-Amz-Expires=600"
    assert got.headers["accept-encoding"] == "identity" and "cookie" not in got.headers
    assert got.headers["user-agent"] == "specivo-speech-fetch/test"


def test_a_url_that_resolves_to_a_private_address_is_refused(monkeypatch):
    connections: list[Any] = []
    monkeypatch.setattr(egress, "resolve", lambda host, port, timeout: [ipaddress.ip_address("10.1.2.3")])
    monkeypatch.setattr(egress.socket, "create_connection", lambda *a, **k: connections.append(a))
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch("https://media.example.com/in/a.wav", _rules(policy=STRICT), _read_all)
    assert failed.value.code == "address_not_allowed" and not failed.value.transient
    assert connections == []


def test_a_name_resolving_to_public_and_private_addresses_is_refused(monkeypatch):
    answers = [ipaddress.ip_address("93.184.215.14"), ipaddress.ip_address("127.0.0.1")]
    monkeypatch.setattr(egress, "resolve", lambda host, port, timeout: answers)
    with pytest.raises(download.FetchFailed, match="does not call") as failed:
        download.fetch("https://media.example.com/a.wav", _rules(policy=STRICT), _read_all)
    assert failed.value.code == "address_not_allowed"


def test_a_redirect_within_the_list_is_followed_and_one_off_it_is_refused(server: Receiver):
    allowed = url_prefixes.allow_list((f"{_base(server)}/in/",), True, None, http_loopback=True)

    def on_list(t: egress.Target) -> bool:
        return allowed.allows(t.scheme, t.host, t.port, t.path)

    server.script = [Reply(302, b"", headers={"Location": "/in/moved.wav"}), Reply(200, AUDIO)]
    assert download.fetch(f"{_base(server)}/in/a.wav", _rules(on_list), _read_all) == AUDIO
    assert [r.path for r in server.received] == ["/in/a.wav", "/in/moved.wav"]

    server.script = [Reply(302, b"", headers={"Location": "/private/secret.wav"})]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(on_list), _read_all)
    assert failed.value.code == "url_not_allowed"
    assert [r.path for r in server.received][-1] == "/in/a.wav"  # the redirect target was never asked


def test_a_redirect_to_a_private_address_is_refused(server: Receiver):
    server.script = [Reply(307, b"", headers={"Location": "http://10.0.0.7/in/a.wav"})]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(), _read_all)
    assert failed.value.code == "address_not_allowed"


def test_more_than_three_redirects_fail(server: Receiver):
    server.script = [Reply(302, b"", headers={"Location": f"/in/{i}.wav"}) for i in range(4)]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(), _read_all)
    assert failed.value.code == "too_many_redirects"
    assert len(server.received) == 4


def test_an_oversized_body_is_refused_by_its_length(server: Receiver):
    server.script = [Reply(200, AUDIO)]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(max_bytes=1024), _read_all)
    assert failed.value.code == "too_large" and not failed.value.transient


def test_an_encoded_body_is_refused(server: Receiver):
    server.script = [Reply(200, AUDIO, headers={"Content-Encoding": "gzip"})]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(), _read_all)
    assert failed.value.code == "bad_response"


def test_a_server_that_does_not_answer_in_time_is_a_timeout(server: Receiver):
    server.script = [Reply(200, AUDIO, delay_secs=2.0)]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(read_timeout_secs=0.5), _read_all)
    assert failed.value.code == "timeout" and failed.value.transient


def test_a_dripping_body_is_cut_off_at_the_whole_deadline(server: Receiver):
    server.script = [Reply(200, AUDIO[:200], drip_secs=0.05)]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(timeout_secs=1.0, read_timeout_secs=1.0), _read_all)
    assert failed.value.code in ("timeout", "connection_failed") and failed.value.transient


def test_a_body_cut_short_is_not_taken_for_the_whole_file(server: Receiver):
    server.script = [Reply(200, AUDIO[:100], headers={"Content-Length": "500"}, length=False)]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(), _read_all)
    assert failed.value.code == "connection_failed" and failed.value.transient


def test_a_content_length_of_other_digits_is_refused(server: Receiver):
    server.script = [Reply(200, AUDIO[:10], headers={"Content-Length": "\u00b2"}, length=False)]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(), _read_all)
    assert failed.value.code == "bad_response"


def test_a_known_length_past_the_quota_is_refused_before_reading(server: Receiver):
    server.script = [Reply(200, AUDIO)]
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(quota_bytes=100), _read_all)
    assert failed.value.code == "quota_exceeded" and not failed.value.transient


def test_a_site_local_ipv6_address_is_refused():
    assert not egress.address_allowed(ipaddress.ip_address("fec0::1"), STRICT)
    assert egress.address_allowed(ipaddress.ip_address("2001:4860::1"), STRICT)


def test_an_error_status_says_whether_to_try_again(server: Receiver):
    server.script = [Reply(503, b"busy"), Reply(404, b"no")]
    with pytest.raises(download.FetchFailed) as first:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(), _read_all)
    with pytest.raises(download.FetchFailed) as second:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(), _read_all)
    assert (first.value.code, first.value.status, first.value.transient) == ("http_status", 503, True)
    assert (second.value.code, second.value.status, second.value.transient) == ("http_status", 404, False)


def test_a_url_off_the_list_is_never_requested(server: Receiver):
    with pytest.raises(download.FetchFailed) as failed:
        download.fetch(f"{_base(server)}/in/a.wav", _rules(lambda _t: False), _read_all)
    assert failed.value.code == "url_not_allowed" and server.received == []


# -- the API and the housekeeper ------------------------------------------------------


NAMED = "https://media.example.com/in/"


@pytest.fixture
def test_settings(tmp_path, server: Receiver):
    """Fetch by URL on; the deployment allows the local media server and one named host."""
    return local_settings(
        tmp_path,
        url_fetch_enabled=True,
        url_fetch_prefixes=(f"{_base(server)}/", NAMED),
        url_fetch_allow_http_loopback=True,
        url_fetch_allow_cidrs=("127.0.0.0/8",),
    )


def _tenant_prefixes(tenant: Tenant, prefixes: list[str] | None) -> None:
    with begin() as conn:
        tenants.set_policy(conn, tenant.id, url_prefixes.TENANT_POLICY_KEY, prefixes)


def _config(settings: Any, **changes: Any) -> url_fetch.FetchConfig:
    values: dict[str, Any] = {
        "box": SecretBox(TEST_SECRET_KEY),
        "policy": LOOPBACK,
        "prefixes": tuple(settings.url_fetch_prefixes),
        "inherit": False,
        "limits": download.Limits(max_bytes=1 << 20, timeout_secs=5.0, read_timeout_secs=2.0),
        "max_attempts": 3,
        "concurrency": 2,
        "poll_secs": 0.05,
        "quota_defaults": settings,
        "http_loopback": True,
    }
    values.update(changes)
    return url_fetch.FetchConfig(**values)


async def _create(client: AsyncClient, url: str, **fields: Any) -> Any:
    return await client.post("/v1/files", json={"url": url, **fields}, headers=auth_headers())


async def _file(client: AsyncClient, file_id: str) -> dict[str, Any]:
    resp = await client.get(f"/v1/files/{file_id}", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    return resp.json()


def _fetch_row(file_id: str) -> Any:
    with guard.unguarded(), begin() as conn:
        return conn.execute(select(url_fetches).where(url_fetches.c.id == uuid.UUID(file_id))).mappings().one()


def _make_due(file_id: str) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(update(url_fetches).where(url_fetches.c.id == uuid.UUID(file_id)).values(next_attempt_at=utcnow()))


async def test_fetch_by_url_is_off_by_default(client: AsyncClient, tmp_path):
    from specivo_speech.core.settings import get_settings
    from tests.conftest import app, get_test_settings

    assert get_test_settings(tmp_path).url_fetch_enabled is False
    app.dependency_overrides[get_settings] = lambda: get_test_settings(tmp_path)
    resp = await _create(client, "https://media.example.com/in/a.wav")
    assert resp.status_code == 422, resp.text
    error = resp.json()["error"]
    assert error["code"] == "url_not_allowed" and error["details"] == {"reason": "disabled"}


async def test_a_presigned_url_is_fetched_into_a_ready_file(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/in/"])
    url = f"{_base(server)}/in/meeting.wav?X-Amz-Signature=0f0f"
    resp = await _create(client, url, client_ref="call-7")
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["status"] == "pending" and created["bytes"] is None
    assert created["fetch"] == {"status": "pending", "host": "127.0.0.1", "attempts": 0, "error": None}
    assert "X-Amz-Signature" not in resp.text and "meeting" not in resp.text
    assert _fetch_row(created["id"])["sealed_url"].startswith("v1.")

    server.script = [Reply(200, AUDIO)]
    outcomes = url_fetch.fetch_due(_config(settings), helpers.store_of(settings))
    assert [o.ok for o in outcomes if o is not None] == [True]

    file = await _file(client, created["id"])
    assert file["status"] == "ready" and file["bytes"] == len(AUDIO)
    assert file["sha256"] == hashlib.sha256(AUDIO).hexdigest()
    assert file["fetch"] == {"status": "succeeded", "host": "127.0.0.1", "attempts": 1, "error": None}
    assert _fetch_row(created["id"])["sealed_url"] is None
    content = await client.get(f"/v1/files/{created['id']}/content", headers=auth_headers())
    assert content.content == AUDIO


async def test_a_tenant_list_narrower_than_the_deployment_refuses_at_create(
    client: AsyncClient, test_settings, north, server
):
    _tenant_prefixes(north, [f"{_base(server)}/in/"])
    resp = await _create(client, f"{_base(server)}/other/a.wav")
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["details"] == {"reason": "not_on_allow_list"}
    # Without a list of its own the tenant gets nothing (URL_FETCH_TENANT_DEFAULT=none).
    _tenant_prefixes(north, None)
    resp = await _create(client, f"{_base(server)}/in/a.wav")
    assert resp.json()["error"]["details"] == {"reason": "not_on_allow_list"}
    assert server.received == []


async def test_a_url_that_resolves_to_a_private_address_fails_the_file(
    client: AsyncClient, test_settings, north, monkeypatch
):
    settings = test_settings
    _tenant_prefixes(north, [NAMED])
    resp = await _create(client, "https://media.example.com/in/a.wav?sig=1")
    assert resp.status_code == 201, resp.text
    file_id = resp.json()["id"]

    monkeypatch.setattr(egress, "resolve", lambda host, port, timeout: [ipaddress.ip_address("10.1.2.3")])
    url_fetch.fetch_due(_config(settings, policy=STRICT), helpers.store_of(settings))
    file = await _file(client, file_id)
    assert file["status"] == "failed"
    assert file["fetch"]["status"] == "failed" and file["fetch"]["attempts"] == 1
    assert file["fetch"]["error"]["code"] == "address_not_allowed"
    assert _fetch_row(file_id)["sealed_url"] is None


async def test_a_body_past_the_limit_fails_the_file(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    server.script = [Reply(200, AUDIO, length=False)]  # no Content-Length: the limit applies while reading
    limits = download.Limits(max_bytes=4096, timeout_secs=5.0, read_timeout_secs=2.0)
    url_fetch.fetch_due(_config(settings, limits=limits), helpers.store_of(settings))
    file = await _file(client, file_id)
    assert file["status"] == "failed" and file["fetch"]["error"]["code"] == "too_large"
    assert _contents(settings, north, file_id) == {}


async def test_a_timeout_is_tried_again_then_fails(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    config = _config(settings, max_attempts=2, limits=download.Limits(1 << 20, 5.0, 0.3))
    store = helpers.store_of(settings)

    server.script = [Reply(200, AUDIO, delay_secs=1.0)]
    url_fetch.fetch_due(config, store)
    file = await _file(client, file_id)
    assert file["status"] == "pending"
    assert file["fetch"]["status"] == "pending" and file["fetch"]["error"]["code"] == "timeout"
    assert url_fetch.fetch_due(config, store) == []  # waiting for its retry

    _make_due(file_id)
    server.script = [Reply(200, AUDIO, delay_secs=1.0)]
    url_fetch.fetch_due(config, store)
    file = await _file(client, file_id)
    assert file["status"] == "failed" and file["fetch"]["attempts"] == 2


def _lease_ran_out(file_id: str) -> None:
    """As if the claim's lease ended now: the housekeeper that held it never reported."""
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(url_fetches)
            .where(url_fetches.c.id == uuid.UUID(file_id))
            .values(next_attempt_at=utcnow(), lease_expires_at=utcnow())
        )


def _failed_count() -> float:
    from specivo_speech.core.metrics import REGISTRY

    return REGISTRY.get_sample_value("speech_url_fetches_total", {"result": "failed"}) or 0.0


async def test_attempts_that_never_report_count_and_end_the_fetch(
    client: AsyncClient, test_settings, north, server, caplog
):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    config = _config(settings, max_attempts=3)
    for number in (1, 2, 3):
        assert len(url_fetch.claim(config, 1)) == 1
        assert url_fetch.claim(config, 1) == []  # leased
        shown = (await _file(client, file_id))["fetch"]
        assert (shown["status"], shown["attempts"]) == ("pending", number)
        _lease_ran_out(file_id)
    before = _failed_count()
    with caplog.at_level("INFO", logger="housekeeper.url_fetch"):
        assert url_fetch.claim(config, 1) == []
    row = _fetch_row(file_id)
    assert (row["status"], row["last_error"], row["attempts"]) == ("failed", "interrupted", 3)
    assert row["sealed_url"] is None and row["lease_token"] is None and row["finished_at"] is not None
    file = await _file(client, file_id)
    assert file["status"] == "failed" and file["fetch"]["error"]["code"] == "interrupted"
    assert _failed_count() == before + 1
    assert f"Fetch of file {file_id} failed for good after 3 attempts (interrupted)" in caplog.text
    _make_due(file_id)
    assert url_fetch.claim(config, 1) == [] and _failed_count() == before + 1  # closed once
    assert server.received == []


async def test_a_lost_attempt_moves_the_next_one_along_the_schedule(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    config, store = _config(settings, max_attempts=3), helpers.store_of(settings)
    assert len(url_fetch.claim(config, 1)) == 1
    _lease_ran_out(file_id)
    server.script = [Reply(503, b"busy"), Reply(503, b"busy")]
    (second,) = url_fetch.fetch_due(config, store)
    assert second is not None and second.retry_in == url_fetch.RETRY_DELAYS[1]
    _make_due(file_id)
    (third,) = url_fetch.fetch_due(config, store)
    assert third is not None and third.final and third.error == "http_status"
    assert _fetch_row(file_id)["attempts"] == 3


async def test_a_lower_limit_ends_a_fetch_with_its_own_last_error(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    server.script = [Reply(503, b"busy")]
    url_fetch.fetch_due(_config(settings, max_attempts=3), helpers.store_of(settings))
    _make_due(file_id)
    assert url_fetch.claim(_config(settings, max_attempts=1), 1) == []
    row = _fetch_row(file_id)
    assert (row["status"], row["last_error"], row["last_status_code"]) == ("failed", "http_status", 503)


async def test_content_stored_by_a_failed_attempt_is_removed(
    client: AsyncClient, test_settings, north, server, monkeypatch
):
    """The blob store kept the content, but its answer was lost."""
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    server.script = [Reply(200, AUDIO)]
    put = TenantBlobs.put

    def lost(self: TenantBlobs, *args: Any, **kwargs: Any) -> None:
        put(self, *args, **kwargs)
        assert _contents(settings, north, file_id)
        raise OSError("connection lost")

    monkeypatch.setattr(TenantBlobs, "put", lost)
    (outcome,) = url_fetch.fetch_due(_config(settings), helpers.store_of(settings))
    assert outcome is not None and outcome.error == "internal_error" and outcome.retry_in is not None
    assert _contents(settings, north, file_id) == {}


async def test_a_fetch_stopped_on_shutdown_is_tried_again_and_counts(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    config, store = _config(settings, max_attempts=2), helpers.store_of(settings)
    (claimed,) = url_fetch.claim(config, 1)
    server.script = [Reply(200, AUDIO)]
    assert url_fetch.run_one(claimed, config, store, stop=lambda: True) is None
    row = _fetch_row(file_id)
    assert (row["status"], row["attempts"], row["last_error"]) == ("pending", 1, None)
    assert _contents(settings, north, file_id) == {}
    _lease_ran_out(file_id)
    server.script = [Reply(200, AUDIO)]
    (again,) = url_fetch.fetch_due(config, store)
    assert again is not None and again.ok
    assert (await _file(client, file_id))["fetch"]["attempts"] == 2


@pytest.mark.parametrize("second_ended", [True, False], ids=["after the second ended", "while the second runs"])
async def test_a_late_first_attempt_never_touches_the_seconds_content(
    client: AsyncClient, test_settings, north, server, second_ended: bool
):
    """The first attempt's blob store stalls past its lease; a second attempt fetches other
    bytes (the source changed), and then the first one's write lands."""
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    config, store = _config(settings), helpers.store_of(settings)
    older, newer = AUDIO, AUDIO[::-1]

    (first,) = url_fetch.claim(config, 1)
    _lease_ran_out(file_id)
    (second,) = url_fetch.claim(config, 1)
    server.script = [Reply(200, newer), Reply(200, older)]
    second_done = url_fetch.attempt(second, config, store)
    if second_ended:
        assert url_fetch.record(second, *second_done, config, store).ok
    first_done = url_fetch.attempt(first, config, store)
    url_fetch.record(first, *first_done, config, store)
    if not second_ended:
        assert url_fetch.record(second, *second_done, config, store).ok

    file = await _file(client, file_id)
    assert (file["status"], file["sha256"]) == ("ready", hashlib.sha256(newer).hexdigest())
    content = await client.get(f"/v1/files/{file_id}/content", headers=auth_headers())
    assert content.content == newer
    assert list(_contents(settings, north, file_id).values()) == [newer]  # nothing left over
    assert (await client.delete(f"/v1/files/{file_id}", headers=auth_headers())).status_code == 204
    assert _contents(settings, north, file_id) == {}


async def test_a_file_deleted_before_its_fetch_is_not_fetched(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    assert (await client.delete(f"/v1/files/{file_id}", headers=auth_headers())).status_code == 204
    # Closed by the deletion itself, with no claim in between: the sealed URL is gone at once.
    row = _fetch_row(file_id)
    assert row["status"] == "failed" and row["last_error"] == "file_gone" and row["sealed_url"] is None
    assert row["finished_at"] is not None
    assert url_fetch.fetch_due(_config(settings), helpers.store_of(settings)) == []
    assert server.received == []


def _contents(settings: Any, tenant: Tenant, file_id: str) -> dict[str, bytes]:
    """Every blob stored for the file, by key, whichever attempt wrote it."""
    from specivo_speech.blob import keys as blob_keys

    store = helpers.store_of(settings)
    prefix = f"{blob_keys.tenant_prefix(tenant.context)}files/{file_id}/"
    return {info.key: store.read_bytes(info.key) for info in store.list(prefix)}


def _stored(settings: Any, tenant: Tenant, file_id: str) -> bool:
    return bool(_contents(settings, tenant, file_id))


async def _claimed_and_fetched(client: AsyncClient, settings: Any, tenant: Tenant, server: Receiver) -> Any:
    _tenant_prefixes(tenant, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    config = _config(settings)
    (claimed,) = url_fetch.claim(config, 1)
    server.script = [Reply(200, AUDIO)]
    outcome, stored = url_fetch.attempt(claimed, config, helpers.store_of(settings))
    assert outcome.ok and stored is not None and _stored(settings, tenant, file_id)
    return file_id, config, claimed, outcome, stored


async def test_a_file_deleted_during_its_download_keeps_nothing(client: AsyncClient, test_settings, north, server):
    settings = test_settings
    file_id, config, claimed, outcome, stored = await _claimed_and_fetched(client, settings, north, server)
    assert (await client.delete(f"/v1/files/{file_id}", headers=auth_headers())).status_code == 204
    recorded = url_fetch.record(claimed, outcome, stored, config, helpers.store_of(settings))
    assert recorded.error == "file_gone"
    row = _fetch_row(file_id)
    assert row["status"] == "failed" and row["last_error"] == "file_gone" and row["sealed_url"] is None
    assert not _stored(settings, north, file_id)


async def test_a_file_no_longer_pending_turns_a_success_into_file_gone(
    client: AsyncClient, test_settings, north, server
):
    from specivo_speech.store.tables import files as files_table

    settings = test_settings
    file_id, config, claimed, outcome, stored = await _claimed_and_fetched(client, settings, north, server)
    with guard.unguarded(), begin() as conn:  # the file left pending some other way; the fetch did not
        conn.execute(update(files_table).where(files_table.c.id == uuid.UUID(file_id)).values(status="failed"))
    recorded = url_fetch.record(claimed, outcome, stored, config, helpers.store_of(settings))
    assert recorded.error == "file_gone"
    row = _fetch_row(file_id)
    assert row["status"] == "failed" and row["last_error"] == "file_gone" and row["sealed_url"] is None
    assert not _stored(settings, north, file_id)


async def test_a_purge_during_the_download_removes_what_was_stored(
    client: AsyncClient, test_settings, north, server, caplog
):
    from sqlalchemy import delete

    from specivo_speech.store.tables import files as files_table

    settings = test_settings
    file_id, config, claimed, outcome, stored = await _claimed_and_fetched(client, settings, north, server)
    with guard.unguarded(), begin() as conn:  # the purge deletes the file; its fetch goes with it
        conn.execute(delete(files_table).where(files_table.c.id == uuid.UUID(file_id)))
    with caplog.at_level("INFO", logger="housekeeper.url_fetch"):
        recorded = url_fetch.record(claimed, outcome, stored, config, helpers.store_of(settings))
    assert recorded.error == "file_gone"
    assert not _stored(settings, north, file_id)
    assert "was deleted meanwhile" in caplog.text and "lease ran out" not in caplog.text


@pytest.mark.parametrize("length", [True, False])
async def test_a_body_past_the_remaining_quota_ends_quota_exceeded(
    client: AsyncClient, test_settings, north, server, monkeypatch, length: bool
):
    from types import SimpleNamespace

    from specivo_speech.store.repos import consumption

    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    file_id = (await _create(client, f"{_base(server)}/in/a.wav")).json()["id"]
    # One GB allowed, all but 1000 bytes used: the 16 KB body does not fit.
    monkeypatch.setattr(consumption, "storage", lambda conn, tenant: consumption.Storage(url_fetch.GB - 1000, 0))
    config = _config(settings, quota_defaults=SimpleNamespace(tenant_storage_gb=1))
    server.script = [Reply(200, AUDIO, length=length)]
    url_fetch.fetch_due(config, helpers.store_of(settings))
    file = await _file(client, file_id)
    assert file["status"] == "failed" and file["fetch"]["error"]["code"] == "quota_exceeded"
    assert not _stored(settings, north, file_id)


async def test_recording_a_fetch_locks_the_tenant_before_the_file(client: AsyncClient, test_settings, north, server):
    """A submit holds the tenant and then locks the file: the recording waits for it outside
    the file's lock, so neither blocks the other for good."""
    import threading

    from specivo_speech.store.repos import files, tenants

    file_id, config, claimed, outcome, stored = await _claimed_and_fetched(client, test_settings, north, server)
    store = helpers.store_of(test_settings)
    recorded: list[Any] = []
    with begin(north.context) as conn:
        tenants.get_own(conn, north.context, lock=True)
        recording = threading.Thread(
            target=lambda: recorded.append(url_fetch.record(claimed, outcome, stored, config, store))
        )
        recording.start()
        recording.join(timeout=0.5)
        assert recording.is_alive()  # it waits for the tenant
        assert files.get(conn, north.context, uuid.UUID(file_id), lock="share") is not None  # a deadlock before
    recording.join(timeout=15)
    assert recorded and recorded[0].ok


async def test_the_retention_sweep_fails_fetches_pending_too_long(client: AsyncClient, test_settings, north, server):
    from datetime import UTC, datetime

    from specivo_speech.core.settings import RetentionSettings
    from specivo_speech.housekeeper.retention import RetentionSweeper

    settings = test_settings
    _tenant_prefixes(north, [f"{_base(server)}/"])
    old = (await _create(client, f"{_base(server)}/in/old.wav")).json()["id"]
    new = (await _create(client, f"{_base(server)}/in/new.wav")).json()["id"]
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(url_fetches)
            .where(url_fetches.c.id == uuid.UUID(old))
            .values(created_at=datetime(2000, 1, 1, tzinfo=UTC))
        )
    sweeper = RetentionSweeper(helpers.store_of(settings), RetentionSettings().retention_limits())
    sweeper.fetch_max_age_secs = 86400.0
    report = sweeper.run_once()
    assert report.url_fetches_expired == 1 and not report.failed_steps
    row = _fetch_row(old)
    assert row["status"] == "failed" and row["last_error"] == "expired" and row["sealed_url"] is None
    file = await _file(client, old)
    assert file["status"] == "failed" and file["fetch"]["error"]["code"] == "expired"
    assert _fetch_row(new)["status"] == "pending" and _fetch_row(new)["sealed_url"] is not None


def test_the_backstop_never_cuts_a_fetch_short(test_settings):
    short = test_settings.model_copy(update={"url_fetch_max_age_secs": 3600.0})
    assert url_fetch.max_age_secs(short) > 3 * short.url_fetch_timeout_secs
    assert url_fetch.max_age_secs(test_settings) == 86400.0


async def test_fetch_off_is_answered_before_the_body_is_read(client: AsyncClient, tmp_path):
    from specivo_speech.core.settings import get_settings
    from tests.conftest import app, get_test_settings

    app.dependency_overrides[get_settings] = lambda: get_test_settings(tmp_path)
    headers = {**auth_headers(), "Content-Type": "application/json"}
    resp = await client.post("/v1/files", content=b"{not json", headers=headers)
    assert resp.status_code == 422 and resp.json()["error"]["details"] == {"reason": "disabled"}, resp.text


async def test_a_fetched_file_can_go_without_an_expiry_notice(client: AsyncClient, test_settings, north, server):
    from specivo_speech.api.v1.idempotency import fingerprint
    from specivo_speech.store.tables import idempotency_keys

    _tenant_prefixes(north, [f"{_base(server)}/"])
    url = f"{_base(server)}/a.wav"
    quiet = await _create(client, url, notify_before_expiry=False)
    assert quiet.status_code == 201 and quiet.json()["notify_before_expiry"] is False
    assert (await _file(client, quiet.json()["id"]))["notify_before_expiry"] is False
    headers = {**auth_headers(), "Idempotency-Key": "fetch-without-the-option"}
    usual = await client.post("/v1/files", json={"url": url}, headers=headers)
    assert usual.status_code == 201 and usual.json()["notify_before_expiry"] is True
    # A request without the option has the fingerprint it had before the option existed.
    plain = {"url": url, "filename": None, "client_ref": None, "metadata": None, "ttl_seconds": None}
    with guard.unguarded(), begin() as conn:
        stored = conn.execute(select(idempotency_keys.c.request_hash)).scalar_one()
    assert stored == fingerprint("files.create", plain)


async def test_the_same_key_with_another_url_is_refused(client: AsyncClient, test_settings, north, server):
    _tenant_prefixes(north, [f"{_base(server)}/"])
    headers = {**auth_headers(), "Idempotency-Key": "fetch-1"}
    first = await client.post("/v1/files", json={"url": f"{_base(server)}/a.wav"}, headers=headers)
    again = await client.post("/v1/files", json={"url": f"{_base(server)}/a.wav"}, headers=headers)
    other = await client.post("/v1/files", json={"url": f"{_base(server)}/b.wav"}, headers=headers)
    assert first.status_code == 201 and again.status_code == 201
    assert again.headers["Idempotency-Replayed"] == "true" and again.json()["id"] == first.json()["id"]
    assert again.json()["fetch"]["status"] == "pending"
    assert other.status_code == 409 and other.json()["error"]["code"] == "idempotency_key_reused"


async def test_a_url_with_credentials_or_another_scheme_is_refused(client: AsyncClient, test_settings, north):
    for url, reason in (
        ("https://user:pw@media.example.com/a.wav", "invalid_url"),
        ("ftp://media.example.com/a.wav", "scheme_not_allowed"),
    ):
        resp = await _create(client, url)
        assert resp.status_code == 422 and resp.json()["error"]["details"] == {"reason": reason}, resp.text


def test_the_tenant_prefix_key_matches_the_command():
    from specivo_speech.cli.keys import URL_FETCH_KEY

    assert URL_FETCH_KEY == url_prefixes.TENANT_POLICY_KEY


def test_bodies_stream_into_the_sink_in_chunks(server: Receiver):
    server.script = [Reply(200, AUDIO, length=False)]
    sizes: list[int] = []

    def sink(body: Any) -> bytes:
        out = io.BytesIO()
        while chunk := body.read(1000):
            sizes.append(len(chunk))
            out.write(chunk)
        return out.getvalue()

    assert download.fetch(f"{_base(server)}/in/a.wav", _rules(), sink) == AUDIO
    assert max(sizes) <= 1000


def test_tenants_set_url_fetch_prefixes(db, monkeypatch, capsys):
    from specivo_speech.cli.keys import tenants_main
    from specivo_speech.store.tables import tenants as tenants_table
    from tests.test_audit_log import audit_rows

    monkeypatch.setenv("URL_FETCH_PREFIXES", "https://media.example.com/")
    assert tenants_main(["create", "lake"]) == 0
    assert tenants_main(["set", "lake", "--url-fetch-prefixes", "https://media.example.com/lake/"]) == 0
    assert tenants_main(["set", "lake", "--url-fetch-prefixes", "https://other.example.com/"]) == 1  # outside
    assert tenants_main(["set", "lake", "--url-fetch-prefixes", "https://media.example.com/lake"]) == 1  # no "/"
    capsys.readouterr()
    assert tenants_main(["quotas", "lake"]) == 0
    assert "url_fetch_prefixes           https://media.example.com/lake/" in capsys.readouterr().out
    assert tenants_main(["set", "lake", "--url-fetch-prefixes", "none"]) == 0
    assert tenants_main(["set", "lake", "--url-fetch-prefixes", "default"]) == 0
    with guard.unguarded(), begin() as conn:
        policy = conn.execute(select(tenants_table.c.policy).where(tenants_table.c.name == "lake")).scalar_one()
    assert policy == {}
    changed = [r.details for r in audit_rows("tenant.settings_changed")]
    assert [d["url_fetch_prefixes"] for d in changed] == [1, 0, "default"]
