"""Remote engines at submit and in the capabilities: the processing policy over what runs.

The workers register remote models only when their deployment allows remote engines;
here the remaining levels narrow the snapshot for one request (``core.remote_policy``):
the API's own ``REMOTE_ENGINES_ENABLED``, the tenant's vendor (and region) allow-list, the
key's ``remote_allowed`` and the request's ``processing``; and a vendor needs a credential
(the tenant's own when its policy allows own credentials, else the deployment's) whose
endpoint's region, the operator's (``core.remote_policy.target_of``), the tenant allows. A
remote model any of them refuses is removed before the planner sees the models, so it is
never chosen, and a pin of it is 422
``policy_forbids_remote`` naming the level that refused. ``Allowance.grant`` is what the job
keeps of it: the credential of each vendor its plan uses.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.services import capabilities
from specivo_speech.api.v1.services.capabilities import Snapshot
from specivo_speech.core import remote_policy
from specivo_speech.core.remote_policy import RecordedCredential, RemotePolicy
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.pipeline.planner import Available
from specivo_speech.pipeline.pool_choice import PoolModels, joined
from specivo_speech.registry.catalogue import ModelEntry
from specivo_speech.store.repos import tenants, vendor_credentials
from specivo_speech.store.rows import TenantRow, VendorCredentialRow

CREDENTIAL = remote_policy.CREDENTIAL


@dataclass(frozen=True)
class Allowance:
    """One request's policy and the credential per vendor it would use."""

    policy: RemotePolicy
    credentials: Mapping[str, VendorCredentialRow] = field(default_factory=dict)

    def refusal(self, entry: ModelEntry) -> str | None:
        """The level that keeps ``entry`` from running for this request (None: it may)."""
        if entry.location != "remote":
            return None
        vendor = entry.vendor or ""
        found = self.policy.vendor_refusal(vendor)
        if found is not None:
            return found
        row = self.credentials.get(vendor)
        endpoints = remote_policy.endpoints_of(entry.options)
        target = remote_policy.target_of(row.scope, row.endpoint, row.region, endpoints) if row is not None else None
        if target is None:
            return CREDENTIAL
        return self.policy.refusal(vendor, target.region)

    def grant(self, entries: Iterable[ModelEntry]) -> dict[str, Any]:
        """The remote part of the request of a job that plans ``entries``: empty for a key or
        a request that may not send audio out."""
        if not self.policy.key_allowed or self.policy.processing != remote_policy.ANY:
            return {}
        vendors = dict.fromkeys(e.vendor for e in entries if e.location == "remote" and e.vendor)
        rows = {v: row for v in vendors if (row := self.credentials.get(v)) is not None}
        return remote_policy.grant(
            {vendor: RecordedCredential(row.scope, str(row.id), row.endpoint) for vendor, row in rows.items()}
        )


@dataclass(frozen=True)
class Asking:
    """Who asks: the tenant (its row, None before it is read), the key's permission and the
    request's ``processing``."""

    tenant: TenantContext
    settings: Settings
    own: TenantRow | None
    key_allowed: bool
    processing: str = remote_policy.ANY


def allowance(conn: Connection, asking: Asking) -> Allowance:
    """The request's allowance; the credentials are read only when some vendor may be used."""
    policy = RemotePolicy.of(
        enabled=asking.settings.remote_engines_enabled,
        tenant_policy=asking.own.policy if asking.own is not None else None,
        key_allowed=asking.key_allowed,
        processing=asking.processing,
    )
    if not policy.any_remote:
        return Allowance(policy)
    return Allowance(policy, vendor_credentials.by_vendor(conn, asking.tenant, own=policy.own_credentials))


def narrowed(snap: Snapshot, allowed: Allowance) -> tuple[Snapshot, dict[str, str]]:
    """The snapshot without the remote models ``allowed`` refuses, and those models' ids
    with the level that refused each."""
    models = joined([*snap.pools, *snap.away]).entries.values()
    refused = {e.id: why for e in models if (why := allowed.refusal(e)) is not None}
    if not refused:
        return snap, {}
    return replace(snap, pools=_without(snap.pools, refused), away=_without(snap.away, refused)), refused


def _without(pools: Iterable[PoolModels], refused: Mapping[str, str]) -> tuple[PoolModels, ...]:
    return tuple(
        replace(pool, available=Available.of(e for e in pool.available.entries.values() if e.id not in refused))
        for pool in pools
    )


def check_pins(pins: Mapping[str, str], refused: Mapping[str, str], snap: Snapshot) -> None:
    """422 ``policy_forbids_remote`` for a pinned model the policy removed."""
    for stage, model_id in pins.items():
        level = refused.get(model_id)
        if level is None:
            continue
        entry = snap.catalogue.entries.get(model_id)
        message = remote_policy.REFUSALS.get(level, "The processing policy does not allow this remote model.")
        details = {"stage": stage, "model": model_id, "vendor": entry.vendor if entry else None, "level": level}
        raise ApiError(422, ErrorCode.POLICY_FORBIDS_REMOTE, message, details=details)


def _has_remote(snap: Snapshot) -> bool:
    """Some pool has a remote model. Without a pool to plan for the answer is 503, whatever
    the policy says."""
    found = joined([*snap.pools, *snap.away]).entries.values() if snap.pools else ()
    return any(e.location == "remote" for e in found)


def for_request(
    conn: Connection, asking: Asking, snap: Snapshot, pins: Mapping[str, str]
) -> tuple[Snapshot, Allowance]:
    """The snapshot this request is planned against (a refused pin is 422), and the allowance
    it was narrowed by."""
    allowed = allowance(conn, asking)
    if not _has_remote(snap):
        return snap, allowed
    kept, refused = narrowed(snap, allowed)
    check_pins(pins, refused, snap)
    return kept, allowed


def snapshot_for(conn: Connection, tenant: TenantContext, settings: Settings, *, key_allowed: bool) -> Snapshot:
    """What this key can use now (``GET /v1/capabilities``, ``GET /v1/models``): the live
    workers' models without the remote ones its policy refuses."""
    snap = capabilities.snapshot(conn, settings)
    if not _has_remote(snap):
        return snap
    asking = Asking(tenant, settings, tenants.get_own(conn, tenant), key_allowed)
    return narrowed(snap, allowance(conn, asking))[0]
