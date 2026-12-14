"""URL prefixes of fetch by URL: their syntax, how a URL matches one, and how a deployment's
list and a tenant's list combine. Added in 0.4.0.

A prefix is ``https://host[:port]/path/``: a scheme, a host, an optional port and a path that
ends in ``/``; no user name, query or fragment. A URL matches a prefix when its scheme, host
(lower case, IDNA) and port are the same and its path starts with the prefix's path. A path
that must end in ``/`` cannot match a longer name by accident (``/rec`` would match
``/recordings-private``); a URL whose path has a segment of dots only (also
percent-encoded), a ``;``, a ``%25``, a backslash or an encoded ``/`` or ``\\`` never
matches, so neither ``/media/../private`` nor ``/media/..;/private`` nor
``/media/%252e%252e/private`` is inside ``/media/``. ``http://`` prefixes exist only with
``URL_FETCH_ALLOW_HTTP_LOOPBACK`` and a loopback host.

A URL may be fetched when it matches one of the deployment's prefixes (``URL_FETCH_PREFIXES``)
**and** one of its tenant's (``tenants.policy["url_fetch_prefixes"]``); a tenant without its
own list gets the deployment's (``URL_FETCH_TENANT_DEFAULT=inherit``) or nothing (``none``,
the default). A tenant's list can therefore only narrow the deployment's.

Only the standard library: ``core`` imports nothing else of the package.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

# The key of ``tenants.policy`` that holds a tenant's own prefix list.
TENANT_POLICY_KEY = "url_fetch_prefixes"
MAX_PREFIX_CHARS = 1024
_DEFAULT_PORTS = {"https": 443, "http": 80}


@dataclass(frozen=True, slots=True)
class Prefix:
    scheme: str
    host: str  # lower case, IDNA; an IPv6 literal without brackets
    port: int
    path: str  # starts and ends with "/"

    @property
    def text(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        port = "" if self.port == _DEFAULT_PORTS[self.scheme] else f":{self.port}"
        return f"{self.scheme}://{host}{port}{self.path}"

    def matches(self, scheme: str, host: str, port: int, path: str) -> bool:
        """``path`` is the URL's path with its query (as ``egress.Target.path``)."""
        return (
            (scheme, host, port) == (self.scheme, self.host, self.port)
            and path.startswith(self.path)
            and not has_dot_segments(path)
        )


def _host(raw: str) -> str:
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        pass
    try:
        return raw.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("the host is not a valid name") from exc


def parse_prefix(text: str, *, http_loopback: bool = False) -> Prefix:
    """A prefix from its text; ``ValueError`` (naming what is wrong, never the text) when it
    is not one. ``http://`` only with ``http_loopback`` and a loopback host."""
    text = text.strip()
    if not text or len(text) > MAX_PREFIX_CHARS or any(c.isspace() or ord(c) < 32 for c in text):
        raise ValueError("a prefix is a URL of at most 1024 characters, without spaces")
    try:
        parts = urlsplit(text)
        hostname, port = parts.hostname, parts.port
    except ValueError as exc:
        raise ValueError("a prefix must be a URL") from exc
    if parts.scheme.lower() not in _DEFAULT_PORTS or not hostname:
        raise ValueError("a prefix starts with https:// and a host")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment or "?" in text:
        raise ValueError("a prefix has no user name, query or fragment")
    path = parts.path or "/"
    if not path.endswith("/") or has_dot_segments(path) or not path.isascii():
        raise ValueError(
            "a prefix's path ends with '/', is ASCII and has no dot-only segment, ';', '%25',"
            " backslash or encoded slash"
        )
    scheme = parts.scheme.lower()
    host = _host(hostname)
    if scheme == "http" and not (http_loopback and _loopback(host)):
        raise ValueError("an http:// prefix needs URL_FETCH_ALLOW_HTTP_LOOPBACK and a loopback host")
    return Prefix(scheme, host, port or _DEFAULT_PORTS[scheme], path)


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def parse_prefixes(values: Sequence[str], *, http_loopback: bool = False) -> tuple[Prefix, ...]:
    return tuple(parse_prefix(str(v), http_loopback=http_loopback) for v in values)


# Never in a path that may match: a backslash or an encoded "/" or "\" (read as a separator
# by some servers), ";" (path parameters: "/media/..;/x" is "/x" to some servers) and "%25"
# (an encoded "%": decoded twice, "%252e%252e" becomes "..").
_REFUSED_IN_PATH = ("%2f", "%5c", "\\", ";", "%25")


def has_dot_segments(path: str) -> bool:
    """A path that may not match: a segment of dots only (``.``, ``..``, ``...``; also
    percent-encoded), or one of ``_REFUSED_IN_PATH`` anywhere before the query."""
    raw = path.split("?", 1)[0]
    lowered = raw.lower()
    if any(token in lowered for token in _REFUSED_IN_PATH):
        return True
    return any(segment and set(segment) == {"."} for segment in unquote(raw).split("/"))


@dataclass(frozen=True, slots=True)
class AllowList:
    """The prefixes one tenant may fetch from: a URL must match one of ``deployment`` and one
    of ``tenant``."""

    deployment: tuple[Prefix, ...]
    tenant: tuple[Prefix, ...]

    def allows(self, scheme: str, host: str, port: int, path: str) -> bool:
        return any(p.matches(scheme, host, port, path) for p in self.deployment) and any(
            p.matches(scheme, host, port, path) for p in self.tenant
        )


def allow_list(
    deployment: Sequence[str], inherit: bool, tenant_policy: Mapping[str, Any] | None, *, http_loopback: bool = False
) -> AllowList:
    """The allow-list of one tenant: the deployment's prefixes and the tenant's own (absent:
    the deployment's when ``inherit``, else none). A malformed stored list allows nothing."""
    ours = parse_prefixes(deployment, http_loopback=http_loopback)
    own = tenant_policy.get(TENANT_POLICY_KEY) if isinstance(tenant_policy, Mapping) else None
    if own is None:
        return AllowList(ours, ours if inherit else ())
    try:
        theirs = parse_prefixes(own, http_loopback=http_loopback) if isinstance(own, list) else ()
    except ValueError:
        theirs = ()
    return AllowList(ours, theirs)


def within(prefix: Prefix, outer: Sequence[Prefix]) -> bool:
    """``prefix`` lies inside one of ``outer`` (a tenant's prefix inside the deployment's)."""
    return any(o.matches(prefix.scheme, prefix.host, prefix.port, prefix.path) for o in outer)
