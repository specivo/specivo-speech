"""Who may send audio out of the deployment: the four levels of the processing policy.

Audio goes to a remote vendor only when every level allows it; each level can only narrow
what the one above allows (the models and routing design, section 5):

1. **Deployment:** ``REMOTE_ENGINES_ENABLED`` (default off).
2. **Tenant:** ``tenants.policy["remote_vendors"]``, the vendor keys the tenant allows
   (absent or empty: none, so local only), and ``tenants.policy["remote_regions"]`` (absent:
   any region; a list: the credential's region must be one of them).
3. **API key:** ``api_keys.remote_allowed`` (default false): a key sends audio out only when
   it was given that right (``keys create --allow-remote``, ``keys remote PREFIX on``).
4. **Request:** ``processing``: ``local`` (never remote) or ``any`` (the default: whatever
   the levels above allow).

A vendor credential (the tenant's own, else the deployment's) is needed besides; that is
the caller's check (``store.repos.vendor_credentials``). The submit records which one the job
uses (``grant``), and its worker never uses another one instead (``recorded_credential``).
``RemotePolicy.refusal`` names the first level that refuses, for the 422
``policy_forbids_remote`` and the worker's re-check.

**Where audio goes is the operator's data.** A remote catalogue entry lists the vendor's
endpoints with their regions (``options.endpoints``: ``[{url, region}]``). A tenant's own
credential (only with ``tenants.policy["remote_own_credentials"]``, default off) supplies
its secret and may only pick one of those endpoints; the region the tenant's
``remote_regions`` is checked against is the listed endpoint's, never one the tenant
declares (``target_of``). The deployment's credential (set by the operator on the command
line) may name another endpoint, with the region the operator gives it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

# ``tenants.policy`` keys.
TENANT_VENDORS_KEY = "remote_vendors"
TENANT_REGIONS_KEY = "remote_regions"
TENANT_OWN_CREDENTIALS_KEY = "remote_own_credentials"
# The catalogue option of a remote entry that lists its vendor's endpoints.
ENDPOINTS_OPTION = "endpoints"

# The request's ``processing``.
LOCAL = "local"
ANY = "any"
PROCESSING = (ANY, LOCAL)

# The levels, as ``refusal`` names them.
DEPLOYMENT = "deployment"
TENANT = "tenant"
REGION = "region"
KEY = "key"
REQUEST = "request"
CREDENTIAL = "credential"

VENDOR_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"
REGION_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"
_VENDOR = re.compile(VENDOR_PATTERN)
_REGION = re.compile(REGION_PATTERN)


def parse_names(values: Iterable[str], kind: str = "vendor") -> list[str]:
    """Vendor keys or regions (lower case, ``a-z0-9-``), deduplicated in order;
    ``ValueError`` for one that is not."""
    pattern = _VENDOR if kind == "vendor" else _REGION
    out: list[str] = []
    for raw in values:
        name = str(raw).strip().lower()
        if not pattern.match(name):
            raise ValueError(f"{kind} {raw!r} is not a key of lower-case letters, digits and '-' (1 to 40)")
        if name not in out:
            out.append(name)
    return out


def _names(value: Any, kind: str) -> frozenset[str] | None:
    """A stored list as a set; None when absent; empty for a malformed value (which
    allows nothing)."""
    if value is None:
        return None
    if not isinstance(value, list):
        return frozenset()
    try:
        return frozenset(parse_names(value, kind))
    except ValueError:
        return frozenset()


@dataclass(frozen=True, slots=True)
class Endpoint:
    """An endpoint the operator lists for a vendor (a base URL, normalised) and its region."""

    url: str
    region: str | None = None


def normal_endpoint(url: str) -> str:
    """``url`` as endpoints are compared: scheme and host in lower case, no trailing ``/``;
    ``ValueError`` for one that is not an http(s) base URL without query or fragment."""
    if not isinstance(url, str) or not url or len(url) > 2048 or url != url.strip():
        raise ValueError("an endpoint is an http(s) URL")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("https", "http") or not parts.hostname:
        raise ValueError("an endpoint is an http(s) URL")
    if parts.query or parts.fragment or "@" in parts.netloc or "?" in url or "#" in url:
        raise ValueError("an endpoint has no user, query or fragment")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


def endpoints_of(options: Mapping[str, Any]) -> tuple[Endpoint, ...]:
    """A remote entry's ``options.endpoints`` (absent: none); ``ValueError`` for a
    malformed list."""
    raw = options.get(ENDPOINTS_OPTION) if isinstance(options, Mapping) else None
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple):
        raise ValueError("options.endpoints is a list of {url, region}")
    found: list[Endpoint] = []
    for item in raw:
        if not isinstance(item, Mapping) or set(item) - {"url", "region"}:
            raise ValueError("options.endpoints is a list of {url, region}")
        region = item.get("region")
        if region is not None:
            region = parse_names([region], "region")[0]
        found.append(Endpoint(normal_endpoint(item.get("url")), region))
    return tuple(found)


def listed(endpoint: str, endpoints: Sequence[Endpoint]) -> Endpoint | None:
    """The listed endpoint ``endpoint`` is (compared normalised), or None."""
    try:
        wanted = normal_endpoint(endpoint)
    except ValueError:
        return None
    return next((e for e in endpoints if e.url == wanted), None)


def tenant_endpoint(endpoint: str | None, endpoints: Sequence[Endpoint]) -> Endpoint:
    """The endpoint a tenant's credential uses: one the operator lists (``endpoint``, or
    the first listed when None); ``ValueError`` with the reason otherwise."""
    if not endpoints:
        raise ValueError("The deployment lists no endpoint for this vendor; only its own credential can be used.")
    if endpoint is None:
        return endpoints[0]
    found = listed(endpoint, endpoints)
    if found is None:
        raise ValueError("The endpoint is not one the deployment lists for this vendor.")
    return found


@dataclass(frozen=True, slots=True)
class Target:
    """Where a credential's calls go and the region the policy checks."""

    endpoint: str
    region: str | None


def target_of(scope: str, endpoint: str, region: str | None, endpoints: Sequence[Endpoint]) -> Target | None:
    """The target of a credential (``scope`` ``tenant`` or ``deployment``) for a model
    listing ``endpoints``: a listed endpoint has the listed region; a tenant's credential
    must use a listed endpoint (None otherwise: it is not usable for this model); the
    deployment's may use another, with the region the operator set on it."""
    found = listed(endpoint, endpoints)
    if found is not None:
        return Target(endpoint, found.region)
    if scope == "deployment":
        return Target(endpoint, region)
    return None


# The member of a job's stored request that the worker checks before audio leaves
# (``grant``). The API never shows it: the deployment's endpoint is not the tenant's to know.
GRANT = "remote"


@dataclass(frozen=True, slots=True)
class RecordedCredential:
    """The credential a job was submitted to use for a vendor: whose it is (``scope``:
    ``tenant`` or ``deployment``), its id then, and where it sends."""

    scope: str
    id: str
    endpoint: str


def grant(credentials: Mapping[str, RecordedCredential]) -> dict[str, Any]:
    """The remote part of a job's request: the key's permission at submit and, per vendor of
    its plan, the credential."""
    given: dict[str, Any] = {"key_allowed": True}
    if credentials:
        given["credentials"] = {vendor: asdict(found) for vendor, found in credentials.items()}
    return {GRANT: given}


def _granted(request: Mapping[str, Any] | None) -> Mapping[str, Any]:
    given = (request or {}).get(GRANT)
    return given if isinstance(given, Mapping) else {}


def key_granted(request: Mapping[str, Any] | None) -> bool:
    """The job's key could send audio out when the job was submitted."""
    return _granted(request).get("key_allowed") is True


def recorded_credential(request: Mapping[str, Any] | None, vendor: str) -> RecordedCredential | None:
    """The credential the job was submitted to use for ``vendor`` (None: none recorded)."""
    credentials = _granted(request).get("credentials")
    found = credentials.get(vendor) if isinstance(credentials, Mapping) else None
    if not isinstance(found, Mapping) or found.get("scope") not in ("tenant", "deployment"):
        return None
    return RecordedCredential(str(found["scope"]), str(found.get("id")), str(found.get("endpoint")))


@dataclass(frozen=True, slots=True)
class RemotePolicy:
    """The effective policy of one request (or one job at dispatch)."""

    deployment: bool = False
    vendors: frozenset[str] = frozenset()
    regions: frozenset[str] | None = None  # None: any region
    key_allowed: bool = False
    processing: str = ANY
    own_credentials: bool = False  # the tenant may use credentials of its own

    @classmethod
    def of(
        cls,
        *,
        enabled: bool,
        tenant_policy: Mapping[str, Any] | None,
        key_allowed: bool,
        processing: str = ANY,
    ) -> RemotePolicy:
        policy = tenant_policy if isinstance(tenant_policy, Mapping) else {}
        return cls(
            deployment=bool(enabled),
            vendors=_names(policy.get(TENANT_VENDORS_KEY), "vendor") or frozenset(),
            regions=_names(policy.get(TENANT_REGIONS_KEY), "region"),
            key_allowed=bool(key_allowed),
            processing=processing if processing in PROCESSING else LOCAL,
            own_credentials=policy.get(TENANT_OWN_CREDENTIALS_KEY) is True,
        )

    def refusal(self, vendor: str | None, region: str | None = None) -> str | None:
        """The first level that refuses sending audio to ``vendor`` in ``region``, or
        None when every level allows it."""
        if not self.deployment:
            return DEPLOYMENT
        if self.processing != ANY:
            return REQUEST
        if not self.key_allowed:
            return KEY
        if vendor is None or vendor not in self.vendors:
            return TENANT
        if self.regions is not None and (region is None or region not in self.regions):
            return REGION
        return None

    def vendor_refusal(self, vendor: str | None) -> str | None:
        """``refusal`` before a credential (and so its region) is known."""
        found = self.refusal(vendor, None)
        return None if found == REGION else found

    @property
    def any_remote(self) -> bool:
        """Some vendor may be used (before credentials and regions)."""
        return self.deployment and self.processing == ANY and self.key_allowed and bool(self.vendors)


# What each refusal says (the 422 message and the job error's detail).
REFUSALS: dict[str, str] = {
    DEPLOYMENT: "Remote engines are switched off on this deployment.",
    REQUEST: "The request asks for local processing only.",
    KEY: "This API key may not send audio to remote engines.",
    TENANT: "The tenant's policy does not allow this vendor.",
    REGION: "The tenant's policy does not allow the region of this vendor's credential.",
    CREDENTIAL: "There is no usable credential for this vendor.",
}
