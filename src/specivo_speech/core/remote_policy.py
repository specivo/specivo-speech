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
the caller's check (``store.repos.vendor_credentials``). ``RemotePolicy.refusal`` names the
first level that refuses, for the 422 ``policy_forbids_remote`` and the worker's re-check.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# ``tenants.policy`` keys.
TENANT_VENDORS_KEY = "remote_vendors"
TENANT_REGIONS_KEY = "remote_regions"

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
class RemotePolicy:
    """The effective policy of one request (or one job at dispatch)."""

    deployment: bool = False
    vendors: frozenset[str] = frozenset()
    regions: frozenset[str] | None = None  # None: any region
    key_allowed: bool = False
    processing: str = ANY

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
    "credential": "There is no credential for this vendor.",
}
