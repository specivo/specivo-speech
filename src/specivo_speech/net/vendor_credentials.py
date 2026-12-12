"""Vendor credentials of remote engines: where their endpoints may point, and their sealed
secrets (added in 0.4.0). Shared by the API (a tenant's own), the command line (the
deployment's) and the inference worker (opening one for a job).

- **Endpoints** follow the egress rules (``egress``). A tenant's credential reaches public
  addresses only, over https. A deployment's credential may also reach the networks of
  ``REMOTE_ENGINES_ALLOW_CIDRS`` (a self-hosted server) and, with
  ``REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK``, plain http on loopback. The check runs when a
  credential is stored and again before every call (the address is resolved each time).
- **Secrets** are sealed with a key derived from ``SPEECH_SECRET_KEY`` for vendor credentials
  alone (``core.secrets.VENDOR_CREDENTIALS``: a webhook or fetch secret's key does not open
  one), bound to the credential's owner (its tenant, or the deployment), vendor and
  endpoint: copied to another tenant, vendor or endpoint it does not open.
"""

from __future__ import annotations

import ipaddress
import uuid
from typing import Any, Literal

from specivo_speech.core.secrets import VENDOR_CREDENTIALS, SecretBox, secret_box
from specivo_speech.net import egress

Scope = Literal["tenant", "deployment"]


def endpoint_policy(settings: Any, scope: Scope) -> egress.EgressPolicy:
    """The egress allowance of a credential of ``scope`` (``settings``: ``RemoteEngineSettings``)."""
    if scope == "tenant":
        return egress.EgressPolicy(allow=(), http_loopback=False, tenant_inherits=False)
    return egress.EgressPolicy(
        allow=tuple(ipaddress.ip_network(c) for c in settings.remote_engines_allow_cidrs),
        http_loopback=bool(settings.remote_engines_allow_http_loopback),
        tenant_inherits=False,
    )


def check_endpoint(url: str, policy: egress.EgressPolicy, *, resolve: bool = True) -> egress.Target:
    """The endpoint's syntax and scheme, and (``resolve``) every address of its host;
    ``egress.EgressRefused`` otherwise. No query or fragment: the adapter appends a path."""
    target = egress.parse_url(url)
    if "?" in target.path:
        raise egress.EgressRefused("invalid_url", "The endpoint may not contain a query.")
    if target.scheme == "http" and not policy.http_loopback:
        raise egress.EgressRefused("scheme_not_allowed", "Only https endpoints are allowed.")
    if resolve:
        egress.check(target, policy)
    return target


def box(settings: Any) -> SecretBox | None:
    """The box of vendor credentials (``settings``: with ``secret_keys()``); None without
    ``SPEECH_SECRET_KEY``."""
    current, previous = settings.secret_keys()
    return secret_box(current, previous, purpose=VENDOR_CREDENTIALS)


def _context(tenant_id: uuid.UUID | None, vendor: str, endpoint: str) -> str:
    return f"vendor_credential:{tenant_id or 'deployment'}:{vendor}:{endpoint}"


def seal(sealer: SecretBox, secret: str, tenant_id: uuid.UUID | None, vendor: str, endpoint: str) -> str:
    return sealer.seal(secret.encode(), _context(tenant_id, vendor, endpoint))


def unseal(opener: SecretBox, sealed: str, tenant_id: uuid.UUID | None, vendor: str, endpoint: str) -> str:
    """The secret; ``core.secrets.SecretUnavailable`` when it cannot be opened."""
    return opener.open(sealed, _context(tenant_id, vendor, endpoint)).decode()
