"""``/v1/vendor-credentials`` (added in 0.4.0): a tenant's own vendor credentials.

Only for a tenant whose policy allows credentials of its own
(``tenants.policy["remote_own_credentials"]``, ``remote tenant NAME --own-credentials on``)
and a key that may itself send audio out (``remote_allowed``); else 403
``policy_forbids_remote``. Where audio goes is the operator's: the endpoint must be one the
catalogue lists for the vendor (default the first), and the region the tenant's
``remote_regions`` is checked against is that endpoint's (``core.remote_policy``). The
endpoint is checked as a tenant's too (public addresses only, https;
``net.vendor_credentials``), off the event loop.

The secret is write-only: sealed with the vendor credentials' key (derived from
``SPEECH_SECRET_KEY``) and never answered, logged or put in an error. One credential per
vendor: a new one for the same vendor replaces it, in one statement. Each change writes an
audit row (vendor, scope, region, the endpoint's host; never the secret).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence

from sqlalchemy import Connection

from specivo_speech.api.auth import Principal
from specivo_speech.api.v1.errors import (
    ApiError,
    ErrorCode,
    FieldCode,
    FieldError,
    invalid_params,
    not_found,
    retry_later,
)
from specivo_speech.api.v1.schemas.vendor_credentials import (
    VendorCredential,
    VendorCredentialCreate,
    VendorCredentialList,
)
from specivo_speech.api.v1.services import audit_trail, capabilities
from specivo_speech.core import remote_policy
from specivo_speech.core.ids import new_id
from specivo_speech.core.remote_policy import Endpoint
from specivo_speech.core.secrets import SecretBox
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.net import egress
from specivo_speech.net import vendor_credentials as credentials
from specivo_speech.registry.catalogue import vendor_endpoints
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import tenants, vendor_credentials
from specivo_speech.store.repos.audit import Action
from specivo_speech.store.repos.vendor_credentials import NewCredential
from specivo_speech.store.rows import VendorCredentialRow

_UNAVAILABLE_RETRY_SECS = 300
_NOT_CALLABLE = "The endpoint's host does not resolve to a public address this deployment calls."
_NO_OWN = "This tenant may not use vendor credentials of its own; the deployment's are used."
_NO_REMOTE = "This API key may not send audio to remote engines, so it may not store a vendor credential."


def _box(settings: Settings) -> SecretBox:
    box = credentials.box(settings)
    if box is None:
        raise retry_later(
            503,
            ErrorCode.REMOTE_ENGINES_UNAVAILABLE,
            "Vendor credentials cannot be stored on this deployment (no secret key).",
            _UNAVAILABLE_RETRY_SECS,
        )
    return box


def _endpoints(settings: Settings, vendor: str) -> tuple[Endpoint, ...]:
    return vendor_endpoints(capabilities.catalogue_of(settings), vendor)


def resource(row: VendorCredentialRow, endpoints: Sequence[Endpoint]) -> VendorCredential:
    """The credential; its region is the listed endpoint's (None when it is not listed)."""
    found = remote_policy.listed(row.endpoint, endpoints)
    return VendorCredential(
        id=row.id,
        vendor=row.vendor,
        scope=row.scope,
        label=row.label,
        endpoint=row.endpoint,
        region=found.region if found is not None else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _field_error(message: str) -> ApiError:
    return invalid_params(
        [FieldError(location="body", field="endpoint", code=FieldCode.INVALID_VALUE, message=message)]
    )


async def _check_endpoint(url: str, settings: Settings) -> str:
    """The endpoint's host, or 422 on ``endpoint``. An unresolvable host and a refused
    address get the same answer (no map of internal names)."""
    policy = credentials.endpoint_policy(settings, "tenant")
    try:
        target = await asyncio.to_thread(credentials.check_endpoint, url, policy)
    except egress.EgressRefused as exc:
        hidden = exc.code in ("unresolvable", "address_not_allowed")
        raise _field_error(_NOT_CALLABLE if hidden else str(exc)) from None
    return target.host


def _own_allowed(conn: Connection, tenant: TenantContext) -> bool:
    own = tenants.get_own(conn, tenant)
    return own is not None and own.policy.get(remote_policy.TENANT_OWN_CREDENTIALS_KEY) is True


def _forbidden(message: str, level: str) -> ApiError:
    return ApiError(403, ErrorCode.POLICY_FORBIDS_REMOTE, message, details={"level": level})


async def _check_allowed(principal: Principal) -> None:
    """403 unless the key may send audio out and the tenant may use its own credentials."""
    if not principal.remote_allowed:
        raise _forbidden(_NO_REMOTE, remote_policy.KEY)
    async with abegin(principal.tenant) as conn:
        allowed = await conn.run_sync(_own_allowed, principal.tenant)
    if not allowed:
        raise _forbidden(_NO_OWN, remote_policy.TENANT)


def _store(
    conn: Connection, tenant: TenantContext, new: NewCredential, target: tuple[str, str | None]
) -> VendorCredentialRow:
    host, region = target
    if not _own_allowed(conn, tenant):  # changed since the first check
        raise _forbidden(_NO_OWN, remote_policy.TENANT)
    replaced = vendor_credentials.get_for_vendor(conn, tenant, new.vendor) is not None
    row = vendor_credentials.put(conn, tenant, new)
    audit_trail.record(
        conn,
        Action.VENDOR_CREDENTIAL_CREATED,
        tenant,
        ("vendor_credential", row.id),
        vendor=row.vendor,
        scope="tenant",
        region=region,
        endpoint_host=host,
        replaced=replaced,
    )
    return row


async def create(principal: Principal, body: VendorCredentialCreate, settings: Settings) -> VendorCredential:
    await _check_allowed(principal)
    box = _box(settings)
    endpoints = _endpoints(settings, body.vendor)
    try:
        chosen = remote_policy.tenant_endpoint(body.endpoint, endpoints)
    except ValueError as exc:
        raise _field_error(str(exc)) from None
    host = await _check_endpoint(chosen.url, settings)
    tenant = principal.tenant
    new = NewCredential(
        id=new_id(),
        vendor=body.vendor,
        endpoint=chosen.url,
        sealed_secret=credentials.seal(box, body.secret, tenant.tenant_id, body.vendor, chosen.url),
        label=body.label,
    )
    async with abegin(tenant) as conn:
        row = await conn.run_sync(_store, tenant, new, (host, chosen.region))
    return resource(row, endpoints)


async def list_own(tenant: TenantContext, settings: Settings) -> VendorCredentialList:
    async with abegin(tenant) as conn:
        rows = await conn.run_sync(vendor_credentials.list_own, tenant)
    catalogue = capabilities.catalogue_of(settings)
    return VendorCredentialList(data=[resource(r, vendor_endpoints(catalogue, r.vendor)) for r in rows])


def _delete(conn: Connection, tenant: TenantContext, credential_id: uuid.UUID) -> None:
    row = vendor_credentials.delete_own(conn, tenant, credential_id)
    if row is None:
        raise not_found("vendor credential")
    audit_trail.record(
        conn, Action.VENDOR_CREDENTIAL_DELETED, tenant, ("vendor_credential", row.id), vendor=row.vendor, scope="tenant"
    )


async def delete(tenant: TenantContext, credential_id: uuid.UUID) -> None:
    async with abegin(tenant) as conn:
        await conn.run_sync(_delete, tenant, credential_id)
