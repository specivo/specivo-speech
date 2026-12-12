"""Vendor credentials of remote engines: where their endpoints may point, and their sealed
secrets (added in 0.4.0). Shared by the API (a tenant's own), the command line (the
deployment's) and the inference worker (opening one for a job).

- **Endpoints** follow the egress rules (``egress``). A tenant's credential reaches public
  addresses only, over https. A deployment's credential may also reach the networks of
  ``REMOTE_ENGINES_ALLOW_CIDRS`` (a self-hosted server) and, with
  ``REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK``, plain http on loopback. The check runs when a
  credential is stored and again before every call (the address is resolved each time).
- **Secrets** are sealed with ``SPEECH_SECRET_KEY`` (``core.secrets.SecretBox``), bound to the
  credential's row (its tenant, or none, and its id).
"""

from __future__ import annotations

import ipaddress
import uuid
from typing import Any, Literal

from specivo_speech.core.secrets import SecretBox
from specivo_speech.webhooks import egress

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


def _context(tenant_id: uuid.UUID | None, credential_id: uuid.UUID) -> str:
    return f"vendor_credential:{tenant_id or 'deployment'}:{credential_id}"


def seal(box: SecretBox, secret: str, tenant_id: uuid.UUID | None, credential_id: uuid.UUID) -> str:
    return box.seal(secret.encode(), _context(tenant_id, credential_id))


def unseal(box: SecretBox, sealed: str, tenant_id: uuid.UUID | None, credential_id: uuid.UUID) -> str:
    """The secret; ``core.secrets.SecretUnavailable`` when it cannot be opened."""
    return box.open(sealed, _context(tenant_id, credential_id)).decode()
