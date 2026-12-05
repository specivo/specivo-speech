"""Egress checks of webhook calls: addresses, URLs, DNS rebinding, redirects, limits. No database."""

from __future__ import annotations

import ipaddress
import socket
import time

import pytest

from specivo_speech.webhooks import egress
from specivo_speech.webhooks.egress import EgressPolicy, EgressRefused, SendFailed
from tests.webhook_receiver import Reply, running_receiver

STRICT = EgressPolicy()
LOOPBACK_ALLOWED = EgressPolicy(allow=(ipaddress.ip_network("127.0.0.0/8"),), http_loopback=True)
PUBLIC = "93.184.215.14"  # a public address (never connected to by these tests)


def _ip(text: str) -> egress.IPAddress:
    return ipaddress.ip_address(text)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.1.2.3",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "169.254.1.1",
        "100.64.0.1",  # carrier-grade NAT
        "100.100.100.200",  # a metadata service in CGNAT space
        "0.0.0.0",
        "224.0.0.1",
        "239.255.255.250",
        "255.255.255.255",
        "198.18.0.1",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "fd00:ec2::254",
        "ff02::1",
        "::ffff:127.0.0.1",  # IPv4-mapped
        "::ffff:10.0.0.1",
        "::127.0.0.1",  # IPv4-compatible
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
        "2002:7f00:1::1",  # 6to4 of 127.0.0.1
        "2002:c0a8:101::1",  # 6to4 of 192.168.1.1
        "2001:0:4136:e378:8000:63bf:f5ff:fffe",  # Teredo, client 10.0.0.1
        "::ffff:0:7f00:1",  # IPv4-translated (SIIT) 127.0.0.1
        "::ffff:0:a9fe:a9fe",  # IPv4-translated 169.254.169.254
    ],
)
def test_private_and_special_addresses_are_refused(address: str):
    assert not egress.address_allowed(_ip(address), STRICT)


@pytest.mark.parametrize("address", [PUBLIC, "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(address: str):
    assert egress.address_allowed(_ip(address), STRICT)


def test_the_deployment_can_allow_a_private_network():
    policy = EgressPolicy(allow=(ipaddress.ip_network("10.20.0.0/16"),))
    assert egress.address_allowed(_ip("10.20.3.4"), policy)
    assert egress.address_allowed(_ip("::ffff:10.20.3.4"), policy)
    assert not egress.address_allowed(_ip("10.21.0.1"), policy)


def test_metadata_addresses_are_refused_even_when_allowed():
    policy = EgressPolicy(allow=(ipaddress.ip_network("169.254.0.0/16"), ipaddress.ip_network("fd00::/8")))
    assert egress.address_allowed(_ip("169.254.1.1"), policy)
    assert not egress.address_allowed(_ip("169.254.169.254"), policy)
    assert not egress.address_allowed(_ip("fd00:ec2::254"), policy)
    assert not egress.address_allowed(_ip("::ffff:169.254.169.254"), policy)


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://example.com/x", "scheme_not_allowed"),
        ("file:///etc/passwd", "scheme_not_allowed"),
        ("gopher://example.com/", "scheme_not_allowed"),
        ("https://user:pass@example.com/", "invalid_url"),
        ("https://example.com/#frag", "invalid_url"),
        ("https://exa mple.com/", "invalid_url"),
        ("https://example.com/\nX-Injected: 1", "invalid_url"),
        ("https://example.com:99999/", "invalid_url"),
        ("https:///path", "invalid_url"),
        ("https://exa_mple.com/", "invalid_url"),
        ("https://example.com/" + "a" * 2100, "invalid_url"),
        ("https://[::1", "invalid_url"),
        ("https://example.com\uff03@internal/", "invalid_url"),  # changes under NFKC
        ("https://example.com:0/", "invalid_url"),
        ("https://example.com/caf\u00e9", "invalid_url"),  # percent-encode it instead
        ("https://example.com/?q=\u0e2a", "invalid_url"),
    ],
)
def test_bad_urls_are_refused(url: str, code: str):
    with pytest.raises(EgressRefused) as refused:
        egress.parse_url(url)
    assert refused.value.code == code
    assert url not in str(refused.value)


def test_a_url_is_parsed_with_its_port_and_query():
    target = egress.parse_url("https://Example.COM:8443/hooks?x=1")
    assert (target.scheme, target.host, target.port, target.path) == ("https", "example.com", 8443, "/hooks?x=1")
    assert target.host_header == "example.com:8443"
    assert egress.parse_url("https://[2606:4700::1]/").host_header == "[2606:4700::1]"


def _resolver(*addresses: str, calls: list[str] | None = None):
    def resolve(host: str, port: int, timeout: float) -> list[egress.IPAddress]:
        if calls is not None:
            calls.append(host)
        return [ipaddress.ip_address(a) for a in addresses]

    return resolve


def test_every_resolved_address_is_checked():
    target = egress.parse_url("https://example.com/h")
    with pytest.raises(EgressRefused) as refused:
        egress.check(target, STRICT, _resolver(PUBLIC, "10.0.0.7"))
    assert refused.value.code == "address_not_allowed"
    assert egress.check(target, STRICT, _resolver(PUBLIC)) == [_ip(PUBLIC)]


def test_an_unresolvable_host_is_refused():
    with pytest.raises(EgressRefused) as refused:
        egress.check(egress.parse_url("https://example.com/"), STRICT, _resolver())
    assert refused.value.code == "unresolvable"


def test_plain_http_only_to_loopback_when_allowed():
    http = egress.parse_url("http://example.com/h")
    with pytest.raises(EgressRefused, match="https") as refused:
        egress.check(http, STRICT, _resolver(PUBLIC))
    assert refused.value.code == "scheme_not_allowed"
    with pytest.raises(EgressRefused):
        egress.check(http, EgressPolicy(http_loopback=True), _resolver(PUBLIC))
    with pytest.raises(EgressRefused):  # loopback, but loopback is not an allowed network
        egress.check(http, EgressPolicy(http_loopback=True), _resolver("127.0.0.1"))
    assert egress.check(http, LOOPBACK_ALLOWED, _resolver("127.0.0.1")) == [_ip("127.0.0.1")]


def test_an_ip_literal_is_checked_without_dns():
    with pytest.raises(EgressRefused):
        egress.check_url("https://169.254.169.254/latest/meta-data/", STRICT)
    with pytest.raises(EgressRefused):
        egress.check_url("https://[::ffff:127.0.0.1]/", STRICT)


# -- requests against a local receiver --------------------------------------------------


def test_the_connection_goes_to_the_checked_address_resolved_once(monkeypatch):
    """DNS rebinding: the name is resolved once; the socket connects to that address, never
    to the name (a second lookup could answer differently)."""
    calls: list[str] = []
    connected: list[tuple[str, int]] = []
    real = socket.create_connection

    def record(address, *args, **kwargs):
        connected.append(address)
        return real(address, *args, **kwargs)

    monkeypatch.setattr(egress.socket, "create_connection", record)
    with running_receiver() as receiver:
        monkeypatch.setattr(egress, "resolve", _resolver("127.0.0.1", calls=calls))
        url = f"http://receiver.example.com:{receiver.port}/hooks"
        answer = egress.post(url, b"{}", {"X-Test": "1"}, policy=LOOPBACK_ALLOWED, timeout=5)
    assert answer.status == 200 and answer.excerpt == "ok"
    assert calls == ["receiver.example.com"]
    assert connected == [("127.0.0.1", receiver.port)]
    request = receiver.received[0]
    assert request.headers["host"] == f"receiver.example.com:{receiver.port}"
    assert request.path == "/hooks" and request.body == b"{}"
    assert "cookie" not in request.headers and "authorization" not in request.headers


def test_a_rebinding_name_that_turns_private_is_refused(monkeypatch):
    monkeypatch.setattr(egress, "resolve", _resolver("127.0.0.1"))
    with pytest.raises(EgressRefused) as refused:
        egress.post("https://rebind.example.com/", b"{}", {}, policy=STRICT, timeout=5)
    assert refused.value.code == "address_not_allowed"


def test_redirects_are_not_followed():
    with running_receiver() as receiver:
        receiver.script.append(Reply(302, b"", {"Location": "http://169.254.169.254/latest/meta-data/"}))
        answer = egress.post(receiver.url, b"{}", {}, policy=LOOPBACK_ALLOWED, timeout=5)
    assert answer.status == 302
    assert len(receiver.received) == 1


def test_the_answer_is_read_only_to_the_limit():
    with running_receiver() as receiver:
        receiver.script.append(Reply(200, b"x" * 1_000_000))
        answer = egress.post(receiver.url, b"{}", {}, policy=LOOPBACK_ALLOWED, timeout=5)
    assert answer.status == 200 and len(answer.excerpt) == egress.EXCERPT_CHARS


def test_a_slow_receiver_is_cut_off_at_the_deadline():
    with running_receiver() as receiver:
        receiver.script.append(Reply(200, b"x", delay_secs=3))
        started = time.monotonic()
        with pytest.raises(SendFailed) as failed:
            egress.post(receiver.url, b"{}", {}, policy=LOOPBACK_ALLOWED, timeout=1)
    assert failed.value.code == "timeout"
    assert time.monotonic() - started < 2.5


def test_a_dripping_answer_is_cut_off_at_the_deadline():
    """The status came in time (it counts); the body is cut where the deadline fell."""
    with running_receiver() as receiver:
        receiver.script.append(Reply(200, b"y" * 50, drip_secs=0.1))
        started = time.monotonic()
        answer = egress.post(receiver.url, b"{}", {}, policy=LOOPBACK_ALLOWED, timeout=1)
    assert time.monotonic() - started < 2.5
    assert answer.status == 200 and len(answer.excerpt) < 50


def test_https_to_a_plain_server_fails_the_handshake(monkeypatch):
    with running_receiver() as receiver:
        monkeypatch.setattr(egress, "resolve", _resolver("127.0.0.1"))
        with pytest.raises(SendFailed) as failed:
            egress.post(f"https://receiver.example.com:{receiver.port}/", b"{}", {}, policy=LOOPBACK_ALLOWED, timeout=3)
    assert failed.value.code in ("tls_failed", "connection_failed")


def test_a_closed_port_is_a_connection_failure():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    with pytest.raises(SendFailed) as failed:
        egress.post(f"http://127.0.0.1:{port}/", b"{}", {}, policy=LOOPBACK_ALLOWED, timeout=2)
    assert failed.value.code == "connection_failed"
