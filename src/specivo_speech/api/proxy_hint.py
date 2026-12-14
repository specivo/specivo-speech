"""A log warning for a reverse proxy missing from ``FORWARDED_ALLOW_IPS``, given when the
failed-key throttle refuses a request that such a proxy seems to have relayed: every client
then has the proxy's address and shares its budget of failed lookups, so anyone's wrong keys
can hold back a valid key.

uvicorn puts an address of ``X-Forwarded-For`` in place of the peer's when it trusts the peer.
A request that carries the header and whose client address is not in it came from a peer that is
not trusted. At most one warning an hour per process, and nothing of the request is in it: the
peer's address is in the audit row of the same refusal (``auth.throttled``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

log = logging.getLogger("api.auth")

INTERVAL_SECS = 3600.0

MESSAGE = (
    "The failed-key throttle refused a request with an X-Forwarded-For header from an address that is not trusted "
    "to set it. If that is your reverse proxy, every client counts as that one address, and wrong keys from anyone "
    "can hold back valid keys: list the proxy in FORWARDED_ALLOW_IPS (with PROXY_HEADERS on). The address is in the "
    "audit log (auth.throttled)."
)


def untrusted_peer(host: str | None, forwarded_for: Sequence[str]) -> bool:
    """Whether a request with these ``X-Forwarded-For`` headers and the client address ``host``
    was relayed by a peer whose header was not believed."""
    listed = {address.strip() for header in forwarded_for for address in header.split(",")} - {""}
    return bool(listed) and host not in listed


@dataclass
class ProxyHint:
    """Gives the warning, at most once per ``INTERVAL_SECS``."""

    clock: Callable[[], float] = time.monotonic
    _next: float = float("-inf")

    def throttled(self, host: str | None, forwarded_for: Sequence[str]) -> None:
        """A request was refused by the throttle of failed keys."""
        now = self.clock()
        if now < self._next or not untrusted_peer(host, forwarded_for):
            return
        self._next = now + INTERVAL_SECS
        log.warning(MESSAGE)

    def clear(self) -> None:
        self._next = float("-inf")


PROXY_HINT = ProxyHint()
