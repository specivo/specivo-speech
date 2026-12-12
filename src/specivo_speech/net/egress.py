"""Outbound requests: which addresses the service may call, and one checked POST.

Rules (the security design, section "Outbound requests"):

- ``https`` only. ``http`` only with ``WEBHOOK_ALLOW_HTTP_LOOPBACK`` and only when every
  address of the host is loopback (a receiver on the same machine).
- The host is resolved once and **every** address is checked; the connection is made to
  a checked address, never by a second lookup, so a name that resolves differently a
  moment later (DNS rebinding) cannot redirect it.
- Refused unless the allowance lists them (``EGRESS_ALLOW_CIDRS``, narrowed per tenant
  by ``for_tenant``, added in 0.3.0): loopback, private ranges, link-local,
  carrier-grade NAT, multicast, reserved, unspecified and IPv6 site-local (``fec0::/10``)
  addresses, and the same hidden
  in IPv6 (IPv4-mapped, IPv4-compatible, 6to4, Teredo, NAT64). Cloud metadata addresses
  are refused even when listed.
- No user name or password in the URL; no redirects followed (a 3xx is a failed attempt);
  no proxy; no cookies; nothing decompressed.
- Bounded: one deadline for the whole attempt (connect, TLS, send, the status line and
  headers, at most ``MAX_RESPONSE_BYTES`` of the answer). A watchdog shuts the socket at
  the deadline, so a receiver that answers one byte at a time cannot hold the thread.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
type Resolver = Callable[[str, int, float], list[IPAddress]]

# Answers are read only this far (the delivery log keeps 200 characters).
MAX_RESPONSE_BYTES = 4096
EXCERPT_CHARS = 200
MAX_URL_CHARS = 2048
# Metadata services of cloud platforms: never called, whatever EGRESS_ALLOW_CIDRS says.
ALWAYS_REFUSED: tuple[IPNetwork, ...] = tuple(
    ipaddress.ip_network(n)
    for n in ("169.254.169.254/32", "169.254.170.2/32", "169.254.170.23/32", "100.100.100.200/32", "fd00:ec2::254/128")
)
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
_CONTROL = re.compile(r"[\x00-\x20\x7f]")


class EgressRefused(Exception):
    """The URL may not be called. ``code``: ``invalid_url``, ``scheme_not_allowed``,
    ``address_not_allowed`` or ``unresolvable``. The message never repeats the URL."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SendFailed(Exception):
    """The attempt got no HTTP answer. ``code``: ``timeout``, ``connection_failed`` or
    ``tls_failed``. ``sent``: the request had started to go out (``request`` only), so the
    receiver may have it."""

    def __init__(self, code: str, message: str, *, sent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.sent = sent


# The key of ``tenants.policy`` that holds a tenant's own egress allowance: a list of
# CIDRs (an empty list: public addresses only). Absent: ``EGRESS_TENANT_DEFAULT``.
TENANT_POLICY_KEY = "egress_allow_cidrs"


def intersect(own: Sequence[IPNetwork], allowed: Sequence[IPNetwork]) -> tuple[IPNetwork, ...]:
    """The networks in both lists: for each pair that overlaps, the smaller one (CIDR
    blocks either nest or are apart)."""
    found: list[IPNetwork] = []
    for a in own:
        for b in allowed:
            smaller = a if _within(a, b) else (b if _within(b, a) else None)
            if smaller is not None and smaller not in found:
                found.append(smaller)
    return tuple(found)


def _within(inner: IPNetwork, outer: IPNetwork) -> bool:
    return (
        inner.version == outer.version
        and int(inner.network_address) >= int(outer.network_address)
        and int(inner.broadcast_address) <= int(outer.broadcast_address)
    )


def within_any(network: IPNetwork, allowed: Sequence[IPNetwork]) -> bool:
    """``network`` lies inside one of ``allowed``."""
    return any(_within(network, outer) for outer in allowed)


def parse_networks(values: Sequence[str]) -> tuple[IPNetwork, ...]:
    """CIDRs as networks (host bits are cleared); ``ValueError`` for one that is not."""
    return tuple(ipaddress.ip_network(str(v).strip(), strict=False) for v in values)


@dataclass(frozen=True, slots=True)
class EgressPolicy:
    allow: tuple[IPNetwork, ...] = ()
    http_loopback: bool = False
    # A tenant without its own allowance gets ``allow`` (True) or nothing (False).
    tenant_inherits: bool = True

    @classmethod
    def from_settings(cls, settings: Any) -> EgressPolicy:
        return cls(
            allow=tuple(ipaddress.ip_network(c) for c in settings.egress_allow_cidrs),
            http_loopback=bool(settings.webhook_allow_http_loopback),
            tenant_inherits=settings.egress_tenant_default == "inherit",
        )

    def for_tenant(self, tenant_policy: Mapping[str, Any] | None) -> EgressPolicy:
        """The allowance of one tenant (``tenants.policy``): its own list narrowed to the
        deployment's, never wider; without one, the deployment's or nothing
        (``EGRESS_TENANT_DEFAULT``). A malformed stored value allows nothing private."""
        own = tenant_policy.get(TENANT_POLICY_KEY) if isinstance(tenant_policy, Mapping) else None
        if own is None:
            return self if self.tenant_inherits else replace(self, allow=())
        try:
            networks = parse_networks(own) if isinstance(own, list) else ()
        except ValueError:
            networks = ()
        return replace(self, allow=intersect(networks, self.allow))


@dataclass(frozen=True, slots=True)
class Target:
    scheme: str
    host: str  # lower case, IDNA-encoded; an IPv6 literal without brackets
    port: int
    path: str  # path and query, never empty

    @property
    def host_header(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        default = 443 if self.scheme == "https" else 80
        return host if self.port == default else f"{host}:{self.port}"


# -- addresses ----------------------------------------------------------------------


def _embedded_v4(addr: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv4 addresses an IPv6 address carries (and a router may reach)."""
    found = [a for a in (addr.ipv4_mapped, addr.sixtofour) if a is not None]
    if addr.teredo is not None:
        found.append(addr.teredo[1])
    in_siit = int(addr) >> 32 == 0xFFFF0000  # ::ffff:0:a.b.c.d, IPv4-translated (SIIT)
    if in_siit or any(addr in net for net in _NAT64) or (1 < int(addr) < 2**32):  # NAT64, IPv4-compatible
        found.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
    return found


def _public(addr: IPAddress) -> bool:
    # fec0::/10 (deprecated site-local) still routes inside some sites; ``is_global`` says yes.
    site_local = isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local
    return addr.is_global and not addr.is_multicast and not site_local


def address_allowed(addr: IPAddress, policy: EgressPolicy) -> bool:
    """The address (or the IPv4 address an IPv6 form carries) must be public or in an
    allowed network; a metadata address never is."""
    embedded = _embedded_v4(addr) if isinstance(addr, ipaddress.IPv6Address) else []
    if any(form in net for form in (addr, *embedded) for net in ALWAYS_REFUSED if form.version == net.version):
        return False
    # An IPv6 form that carries an IPv4 address reaches that address: judge it by it.
    forms = embedded or [addr]
    return all(_public(form) or any(form in net for net in policy.allow) for form in forms)


# -- URLs ---------------------------------------------------------------------------


def _host(raw: str | None) -> str:
    if not raw:
        raise EgressRefused("invalid_url", "The URL has no host.")
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        pass
    try:
        host = raw.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise EgressRefused("invalid_url", "The URL's host is not a valid name.") from exc
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.?", host):
        raise EgressRefused("invalid_url", "The URL's host is not a valid name.")
    return host


def parse_url(url: str) -> Target:
    """Syntax only: scheme, host, port, no credentials, no fragment, no control characters."""
    if not url or len(url) > MAX_URL_CHARS or _CONTROL.search(url):
        raise EgressRefused("invalid_url", "The URL is empty, too long or contains spaces or control characters.")
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
    except ValueError as exc:  # an unclosed "[", a netloc that changes under NFKC
        raise EgressRefused("invalid_url", "The URL cannot be parsed.") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise EgressRefused("scheme_not_allowed", "Only https URLs are allowed.")
    if parts.username is not None or parts.password is not None:
        raise EgressRefused("invalid_url", "The URL may not contain a user name or password.")
    if parts.fragment:
        raise EgressRefused("invalid_url", "The URL may not contain a fragment.")
    try:
        port = parts.port
    except ValueError as exc:
        raise EgressRefused("invalid_url", "The URL's port is not valid.") from exc
    if port == 0:
        raise EgressRefused("invalid_url", "The URL's port is not valid.")
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    if not path.isascii():
        raise EgressRefused("invalid_url", "The URL's path and query must be ASCII (percent-encode other characters).")
    return Target(scheme=scheme, host=_host(hostname), port=port or (443 if scheme == "https" else 80), path=path)


# -- resolution ---------------------------------------------------------------------

# Lookups that hang keep their thread past the caller's timeout; enough threads that a few
# slow names (one tenant's) do not hold everyone's lookups in the queue.
_resolver_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="egress-dns")


def _getaddrinfo(host: str, port: int) -> list[IPAddress]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    # The scope id of a link-local IPv6 address ("fe80::1%eth0") is dropped: it is refused anyway.
    return list(dict.fromkeys(ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos))


def resolve(host: str, port: int, timeout: float) -> list[IPAddress]:
    """The addresses of ``host`` (a literal: itself), within ``timeout`` seconds."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    future = _resolver_pool.submit(_getaddrinfo, host, port)
    try:
        return future.result(timeout=timeout)
    except (FutureTimeout, OSError, UnicodeError) as exc:
        raise EgressRefused("unresolvable", "The URL's host cannot be resolved.") from exc


def check(
    target: Target, policy: EgressPolicy, resolver: Resolver | None = None, timeout: float = 5.0
) -> list[IPAddress]:
    """Resolve once (``resolver``, by default ``resolve``) and check every address; returns
    the addresses to connect to."""
    addresses = (resolver or resolve)(target.host, target.port, timeout)
    if not addresses:
        raise EgressRefused("unresolvable", "The URL's host cannot be resolved.")
    if not all(address_allowed(a, policy) for a in addresses):
        raise EgressRefused("address_not_allowed", "The URL points to an address this deployment does not call.")
    if target.scheme == "http" and not (policy.http_loopback and all(a.is_loopback for a in addresses)):
        raise EgressRefused("scheme_not_allowed", "Only https URLs are allowed.")
    return addresses


def check_url(url: str, policy: EgressPolicy, resolver: Resolver | None = None) -> Target:
    """The registration check: syntax, scheme, and every address of the host."""
    target = parse_url(url)
    check(target, policy, resolver)
    return target


# -- one request --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Answer:
    status: int
    excerpt: str  # the first characters of the answer's body, printable only


class Deadline:
    """An attempt's one deadline: each step's socket timeout is what is left (at most
    ``step_secs``, when given: a fetch's read timeout), and a watchdog shuts the socket when
    the whole deadline passes."""

    def __init__(self, seconds: float, step_secs: float | None = None) -> None:
        self._end = time.monotonic() + seconds
        self._step = step_secs
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self.expired = False
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def left(self) -> float:
        left = self._end - time.monotonic()
        if left <= 0:
            raise SendFailed("timeout", "The receiver did not answer in time.")
        return left

    def step(self) -> float:
        """The timeout of the next socket step: what is left, at most ``step_secs``."""
        left = self.left()
        return left if self._step is None else min(left, self._step)

    def watch(self, sock: socket.socket) -> socket.socket:
        with self._lock:
            self._sock = sock
        sock.settimeout(self.step())
        return sock

    def _fire(self) -> None:
        with self._lock:
            self.expired = True
            if self._sock is not None:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def cancel(self) -> None:
        self._timer.cancel()


def _connect(addresses: Sequence[IPAddress], port: int, deadline: Deadline) -> socket.socket:
    last: OSError | None = None
    for address in addresses:
        try:
            return socket.create_connection((str(address), port), timeout=deadline.step())
        except OSError as exc:
            last = exc
    raise SendFailed("connection_failed", "Could not connect to the receiver.") from last


def connected(target: Target, policy: EgressPolicy, deadline: Deadline) -> http.client.HTTPConnection:
    """Resolve once, check every address, connect to a checked one (TLS for ``https``, the
    certificate checked against the host name). The connection's socket is watched by
    ``deadline``; close the connection when done. Raises ``EgressRefused`` or ``SendFailed``
    (and ``ssl.SSLError`` or ``OSError``, which ``failure`` maps)."""
    addresses = check(target, policy, timeout=deadline.step())
    sock = deadline.watch(_connect(addresses, target.port, deadline))
    if target.scheme == "https":
        try:
            sock = deadline.watch(ssl.create_default_context().wrap_socket(sock, server_hostname=target.host))
        except BaseException:
            sock.close()
            raise
    conn = http.client.HTTPConnection(target.host, target.port)
    conn.sock = sock  # already connected to a checked address: never a second lookup
    return conn


def failure(exc: Exception, deadline: Deadline) -> SendFailed:
    """The ``SendFailed`` an exception of a request on a ``connected`` connection means."""
    if isinstance(exc, ssl.SSLError):
        return SendFailed("timeout" if deadline.expired else "tls_failed", "The TLS handshake failed.")
    if isinstance(exc, TimeoutError):
        return SendFailed("timeout", "The receiver did not answer in time.")
    code = "timeout" if deadline.expired else "connection_failed"
    return SendFailed(code, "The connection to the receiver failed.")


def excerpt(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    return "".join(c if c.isprintable() else " " for c in text)[:EXCERPT_CHARS]


def _exchange(
    conn: http.client.HTTPConnection, target: Target, body: bytes, headers: dict[str, str], deadline: Deadline
) -> Answer:
    sock = conn.sock  # getresponse() drops it from the connection when the answer closes it
    assert sock is not None
    conn.request("POST", target.path, body=body, headers={"Host": target.host_header, **headers})
    sock.settimeout(deadline.left())
    response = conn.getresponse()
    try:
        sock.settimeout(deadline.left())
        return Answer(response.status, excerpt(response.read(MAX_RESPONSE_BYTES)))
    finally:
        response.close()
        sock.close()


def post(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    policy: EgressPolicy,
    timeout: float,
) -> Answer:
    """One checked POST. Raises ``EgressRefused`` (the URL may not be called) or
    ``SendFailed`` (no HTTP answer); any HTTP status is an ``Answer``."""
    target = parse_url(url)
    deadline = Deadline(timeout)
    conn: http.client.HTTPConnection | None = None
    try:
        conn = connected(target, policy, deadline)
        return _exchange(conn, target, body, headers, deadline)
    except (EgressRefused, SendFailed):
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise failure(exc, deadline) from exc
    finally:
        deadline.cancel()
        if conn is not None:
            conn.close()


# -- a request with an answer to read (remote engines, added in 0.4.0) -------------------


class AnswerTooLarge(Exception):
    """The answer's body is longer than the caller allows (nothing of it is kept)."""


@dataclass(frozen=True, slots=True)
class Reply:
    """A whole bounded answer: the status, the headers the caller asked for (lower-case
    names) and the body."""

    status: int
    headers: Mapping[str, str]
    body: bytes


def _tighten(sock: socket.socket, deadline: Deadline) -> None:
    """The next read's timeout: what is left of the deadline (``SendFailed`` once it has
    passed). A connection the answer closes has given its socket to the response, which
    refuses a new timeout: the one set before ``getresponse()`` stays, and the deadline is
    still checked before every read."""
    left = deadline.step()
    try:
        sock.settimeout(left)
    except OSError:
        pass


def _read_reply(conn: http.client.HTTPConnection, sock: socket.socket, deadline: Deadline, outgoing: Outgoing) -> Reply:
    """The answer, read whole. ``sock`` is kept by the caller: ``getresponse()`` drops it from
    the connection when the answer closes the connection (its body is still to be read)."""
    keep_headers, max_bytes = [h.lower() for h in outgoing.keep_headers], outgoing.max_bytes
    sock.settimeout(deadline.step())
    response = conn.getresponse()
    try:
        headers = {name: value for name in keep_headers if (value := response.getheader(name)) is not None}
        body = bytearray()
        while len(body) <= max_bytes:
            _tighten(sock, deadline)
            part = response.read(min(65536, max_bytes + 1 - len(body)))
            if not part:
                break
            body += part
        if len(body) > max_bytes:
            raise AnswerTooLarge(f"the answer is longer than {max_bytes} bytes")
        return Reply(response.status, headers, bytes(body))
    finally:
        response.close()


@dataclass(frozen=True, slots=True)
class Outgoing:
    """One request for ``request``: what is sent, and its limits. ``connect_timeout`` bounds
    each connect step (None: the whole ``timeout``); ``keep_headers`` are the answer's
    headers the caller reads."""

    method: str
    url: str
    body: bytes
    headers: Mapping[str, str]
    timeout: float
    connect_timeout: float | None = None
    max_bytes: int = MAX_RESPONSE_BYTES
    keep_headers: Sequence[str] = ()

    def __repr__(self) -> str:  # never the URL or the headers (they carry credentials)
        return f"Outgoing({self.method}, {len(self.body)} bytes)"


def request(outgoing: Outgoing, policy: EgressPolicy) -> Reply:
    """One checked request whose answer is read whole, up to ``max_bytes`` (a longer one is
    ``AnswerTooLarge``). The same rules as ``post``: resolved once, every address checked,
    the connection made to a checked address, no redirects followed (a 3xx is a reply), no
    proxy, cookies or decompression, one deadline of ``timeout`` seconds (each connect step
    at most ``connect_timeout``). Raises ``EgressRefused`` or ``SendFailed``; any HTTP
    status is a ``Reply``. Neither the URL nor the headers ever appear in an error."""
    timeout, connect_timeout = outgoing.timeout, outgoing.connect_timeout
    target = parse_url(outgoing.url)
    deadline = Deadline(timeout)
    connecting = Deadline(min(timeout, connect_timeout)) if connect_timeout else deadline
    conn: http.client.HTTPConnection | None = None
    sock: socket.socket | None = None
    sending = False
    try:
        conn = connected(target, policy, connecting)
        connecting.cancel()  # connected: from here the whole call's deadline watches the socket
        sock = conn.sock
        assert sock is not None
        deadline.watch(sock)
        headers = {"Host": target.host_header, **outgoing.headers}
        sending = True
        conn.request(outgoing.method, target.path, body=outgoing.body, headers=headers)
        return _read_reply(conn, sock, deadline, outgoing)
    except SendFailed as exc:
        exc.sent = exc.sent or sending
        raise
    except (EgressRefused, AnswerTooLarge):
        raise
    except (OSError, http.client.HTTPException) as exc:
        failed = failure(exc, deadline)
        failed.sent = sending
        raise failed from exc
    except Exception as exc:
        if not sending:
            raise
        # Anything else once the request had started to go out: the receiver may have it.
        raise SendFailed("connection_failed", "The connection to the receiver failed.", sent=True) from exc
    finally:
        deadline.cancel()
        if connecting is not deadline:
            connecting.cancel()
        if conn is not None:
            conn.close()
        if sock is not None:
            sock.close()
