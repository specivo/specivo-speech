"""``/v1/vendor-credentials`` (added in 0.4.0): a tenant's own vendor credentials.

The secret is write-only: sealed with ``SPEECH_SECRET_KEY`` here and never answered,
logged or put in an error. The endpoint is checked as a tenant's (public addresses only,
https; ``webhooks.vendor_credentials``), off the event loop. One credential per vendor: a
new one for the same vendor replaces it. Each change writes an audit row (vendor, scope,
region, the endpoint's host; never the secret).
"""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ErrorCode, FieldCode, FieldError, invalid_params, not_found, retry_later
from specivo_speech.api.v1.schemas.vendor_credentials import (
    VendorCredential,
    VendorCredentialCreate,
    VendorCredentialList,
)
from specivo_speech.api.v1.services import audit_trail
from specivo_speech.core.ids import new_id
from specivo_speech.core.secrets import SecretBox, secret_box
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import vendor_credentials
from specivo_speech.store.repos.audit import Action
from specivo_speech.store.repos.vendor_credentials import NewCredential
from specivo_speech.store.rows import VendorCredentialRow
from specivo_speech.webhooks import egress
from specivo_speech.webhooks import vendor_credentials as credentials

_UNAVAILABLE_RETRY_SECS = 300
_NOT_CALLABLE = "The endpoint's host does not resolve to a public address this deployment calls."


def _box(settings: Settings) -> SecretBox:
    current, previous = settings.secret_keys()
    box = secret_box(current, previous)
    if box is None:
        raise retry_later(
            503,
            ErrorCode.REMOTE_ENGINES_UNAVAILABLE,
            "Vendor credentials cannot be stored on this deployment (no secret key).",
            _UNAVAILABLE_RETRY_SECS,
        )
    return box


def resource(row: VendorCredentialRow) -> VendorCredential:
    return VendorCredential(
        id=row.id,
        vendor=row.vendor,
        scope=row.scope,
        label=row.label,
        endpoint=row.endpoint,
        region=row.region,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _check_endpoint(url: str, settings: Settings) -> str:
    """The endpoint's host, or 422 on ``endpoint``. An unresolvable host and a refused
    address get the same answer (no map of internal names)."""
    policy = credentials.endpoint_policy(settings, "tenant")
    try:
        target = await asyncio.to_thread(credentials.check_endpoint, url, policy)
    except egress.EgressRefused as exc:
        hidden = exc.code in ("unresolvable", "address_not_allowed")
        message = _NOT_CALLABLE if hidden else str(exc)
        raise invalid_params(
            [FieldError(location="body", field="endpoint", code=FieldCode.INVALID_VALUE, message=message)]
        ) from None
    return target.host


def _store(conn: Connection, tenant: TenantContext, new: NewCredential, host: str) -> VendorCredentialRow:
    replaced = vendor_credentials.get_for_vendor(conn, tenant, new.vendor) is not None
    row = vendor_credentials.put(conn, tenant, new)
    audit_trail.record(
        conn,
        Action.VENDOR_CREDENTIAL_CREATED,
        tenant,
        ("vendor_credential", row.id),
        vendor=row.vendor,
        scope="tenant",
        region=row.region,
        endpoint_host=host,
        replaced=replaced,
    )
    return row


async def create(tenant: TenantContext, body: VendorCredentialCreate, settings: Settings) -> VendorCredential:
    box = _box(settings)
    host = await _check_endpoint(body.endpoint, settings)
    credential_id = new_id()
    new = NewCredential(
        id=credential_id,
        vendor=body.vendor,
        endpoint=body.endpoint,
        sealed_secret=credentials.seal(box, body.secret, tenant.tenant_id, credential_id),
        label=body.label,
        region=body.region,
    )
    async with abegin(tenant) as conn:
        row = await conn.run_sync(_store, tenant, new, host)
    return resource(row)


async def list_own(tenant: TenantContext) -> VendorCredentialList:
    async with abegin(tenant) as conn:
        rows = await conn.run_sync(vendor_credentials.list_own, tenant)
    return VendorCredentialList(data=[resource(r) for r in rows])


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
