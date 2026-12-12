"""One fetch of a URL's body: checked, bounded, handed to a sink.

- The URL must match the tenant's allow-list (``allowed``) and pass the egress check
  (``webhooks.egress``: ``https`` only, the host resolved once, every address public or in
  the deployment's allowance, the connection made to a checked address, TLS checked
  against the host name). The answer must be ``200``.
- Redirects (301, 302, 303, 307, 308): at most ``MAX_REDIRECTS``, each target checked
  again (allow-list, scheme unchanged, addresses), so a redirect cannot leave the list.
- Limits: ``timeout_secs`` for the whole attempt (a watchdog shuts the socket),
  ``read_timeout_secs`` for each step (connect, TLS, the head, every read), ``max_bytes``
  of body (a ``Content-Length`` above it fails at once; a body that grows past it fails
  while it is read). ``Accept-Encoding: identity``; an encoded body is refused, never
  decompressed.
- Sent: ``GET``, ``Host``, a fixed ``User-Agent``, ``Accept: */*``. No cookies, no
  credentials, no proxy.

Failures are ``FetchFailed`` with a short code (never the URL): ``invalid_url``,
``scheme_not_allowed``, ``url_not_allowed``, ``address_not_allowed``, ``unresolvable``,
``too_many_redirects``, ``http_status`` (with ``status``), ``bad_response``, ``too_large``,
``timeout``, ``connection_failed``, ``tls_failed``, ``interrupted`` (``stop`` said so:
the process is stopping). ``transient`` says whether another
attempt may succeed. ``blob.base.TooLarge`` raised by the sink is passed through.
"""

from __future__ import annotations

import http.client
import io
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO, cast
from urllib.parse import urljoin

from specivo_speech.webhooks import egress

MAX_REDIRECTS = 3
REDIRECTS = frozenset({301, 302, 303, 307, 308})
# Read at most this much per read: a sink that asks for "everything" still streams.
READ_CHUNK = 1024 * 1024

type Allowed = Callable[[egress.Target], bool]
type Stop = Callable[[], bool]

_TRANSIENT = frozenset({"timeout", "connection_failed", "unresolvable", "interrupted"})


class FetchFailed(Exception):
    """The fetch failed; ``code`` is stable, the message never repeats the URL."""

    def __init__(self, code: str, message: str, *, status: int | None = None, transient: bool | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.transient = code in _TRANSIENT if transient is None else transient


@dataclass(frozen=True, slots=True)
class Limits:
    max_bytes: int
    timeout_secs: float
    read_timeout_secs: float
    # The tenant's remaining storage (None: no quota): a longer body is ``quota_exceeded``.
    quota_bytes: int | None = None

    @property
    def sink_bytes(self) -> int:
        """The most the sink may store: the smaller of both limits."""
        return self.max_bytes if self.quota_bytes is None else min(self.max_bytes, self.quota_bytes)


@dataclass(frozen=True, slots=True)
class Rules:
    """What one tenant's fetch may do: its allow-list, its egress allowance, the limits."""

    allowed: Allowed
    policy: egress.EgressPolicy
    limits: Limits
    user_agent: str


def url_of(target: egress.Target) -> str:
    return f"{target.scheme}://{target.host_header}{target.path}"


def target_of(url: str, allowed: Allowed) -> egress.Target:
    """The URL's target, when its syntax is valid and it is on the allow-list."""
    try:
        target = egress.parse_url(url)
    except egress.EgressRefused as exc:
        raise FetchFailed(exc.code, str(exc)) from None
    if not allowed(target):
        raise FetchFailed("url_not_allowed", "The URL is not on this tenant's allow-list.")
    return target


def _redirect(current: egress.Target, location: str | None, allowed: Allowed) -> egress.Target:
    if not location:
        raise FetchFailed("bad_response", "A redirect without a Location.")
    target = target_of(urljoin(url_of(current), location.strip()), allowed)
    if target.scheme != current.scheme:
        raise FetchFailed("url_not_allowed", "A redirect may not change the scheme.")
    return target


def _network(exc: Exception, deadline: egress.Deadline) -> FetchFailed:
    failed = exc if isinstance(exc, egress.SendFailed) else egress.failure(exc, deadline)
    return FetchFailed(failed.code, str(failed))


@dataclass(slots=True)
class _Exchange:
    conn: http.client.HTTPConnection
    sock: socket.socket  # kept: getresponse() drops it from the connection when the answer closes it
    response: http.client.HTTPResponse

    def close(self) -> None:
        self.response.close()
        self.conn.close()
        self.sock.close()


def _request(
    target: egress.Target, policy: egress.EgressPolicy, deadline: egress.Deadline, user_agent: str
) -> _Exchange:
    conn: http.client.HTTPConnection | None = None
    try:
        conn = egress.connected(target, policy, deadline)
        sock = conn.sock
        assert sock is not None
        headers = {"Host": target.host_header, "User-Agent": user_agent, "Accept": "*/*", "Accept-Encoding": "identity"}
        conn.request("GET", target.path, headers=headers)
        sock.settimeout(deadline.step())
        return _Exchange(conn, sock, conn.getresponse())
    except egress.EgressRefused as exc:
        raise FetchFailed(exc.code, str(exc)) from None
    except (egress.SendFailed, OSError, http.client.HTTPException) as exc:
        if conn is not None:
            conn.close()
        raise _network(exc, deadline) from None


def _check_answer(response: http.client.HTTPResponse, limits: Limits) -> None:
    status = response.status
    if status != 200:
        transient = status >= 500 or status == 429
        raise FetchFailed("http_status", f"The server answered {status}.", status=status, transient=transient)
    encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
    if encoding != "identity":
        raise FetchFailed("bad_response", "The server sent an encoded body (only identity is accepted).")
    length = response.getheader("Content-Length")
    if length is None:
        return
    digits = length.strip()
    # ASCII digits only: str.isdigit() also takes "²" and other digits int() refuses.
    if not digits or not digits.isascii() or not digits.isdigit():
        raise FetchFailed("bad_response", "The server sent an invalid Content-Length.")
    size = int(digits)
    if size > limits.max_bytes:
        raise FetchFailed("too_large", f"The body is larger than {limits.max_bytes} bytes.")
    if limits.quota_bytes is not None and size > limits.quota_bytes:
        raise FetchFailed("quota_exceeded", "The body would pass the tenant's storage quota.")


class _Body(io.RawIOBase):
    """The answer's body as a stream for the sink: each read within the step timeout; a
    network error is kept so it is not mistaken for the sink's own."""

    def __init__(
        self, response: http.client.HTTPResponse, sock: socket.socket, deadline: egress.Deadline, stop: Stop
    ) -> None:
        self._response = response
        self._sock = sock
        self._deadline = deadline
        self._stop = stop
        self.error: Exception | None = None

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        want = READ_CHUNK if size is None or size < 0 else min(size, READ_CHUNK)
        _check_stop(self._stop)
        try:
            if self._response.isclosed():  # the whole body was read: http.client closed the socket
                data = b""
            else:
                self._sock.settimeout(self._deadline.step())
                data = self._response.read(want)
            if not data and want:
                self._check_complete()
            return data
        except (egress.SendFailed, OSError, http.client.HTTPException) as exc:
            self.error = exc
            raise

    def _check_complete(self) -> None:
        # http.client reports a body cut short (the watchdog shut the socket, or the server
        # closed it) as a plain end: refuse it rather than store a truncated file.
        if self._deadline.expired:
            raise egress.SendFailed("timeout", "The source did not answer in time.")
        left = self._response.length
        if left:
            raise http.client.IncompleteRead(b"", left)


def _check_stop(stop: Stop) -> None:
    if stop():
        raise FetchFailed("interrupted", "The fetch was stopped.")


def _never() -> bool:
    return False


def _store[T](exchange: _Exchange, deadline: egress.Deadline, sink: Callable[[BinaryIO], T], stop: Stop) -> T:
    body = _Body(exchange.response, exchange.sock, deadline, stop)
    try:
        return sink(cast(BinaryIO, body))
    except Exception:
        if body.error is not None:
            raise _network(body.error, deadline) from None
        raise


def fetch[T](url: str, rules: Rules, sink: Callable[[BinaryIO], T], stop: Stop = _never) -> T:
    """Fetch ``url`` and return what ``sink`` makes of its body. Raises ``FetchFailed``
    (or what the sink raises, e.g. ``blob.base.TooLarge``). ``stop`` is asked before each
    request and each read."""
    target = target_of(url, rules.allowed)
    deadline = egress.Deadline(rules.limits.timeout_secs, step_secs=rules.limits.read_timeout_secs)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            _check_stop(stop)
            exchange = _request(target, rules.policy, deadline, rules.user_agent)
            try:
                if exchange.response.status in REDIRECTS:
                    target = _redirect(target, exchange.response.getheader("Location"), rules.allowed)
                    continue
                _check_answer(exchange.response, rules.limits)
                return _store(exchange, deadline, sink, stop)
            finally:
                exchange.close()
        raise FetchFailed("too_many_redirects", f"More than {MAX_REDIRECTS} redirects.")
    finally:
        deadline.cancel()
