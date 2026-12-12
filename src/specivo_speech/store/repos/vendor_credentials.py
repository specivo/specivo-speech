"""Vendor credentials of remote engines (added in 0.4.0).

A tenant's own credential (``vendor_credentials``, one per vendor) wins over the
deployment's (``deployment_vendor_credentials``, one per vendor, the operator's). The
secret arrives sealed (``webhooks.vendor_credentials.seal``, bound to the row)
and is only ever read back sealed: the API answers metadata only, and a worker opens it for
one job. Nothing here logs.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import Connection, Table, Uuid, delete, insert, literal, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, changed, identity, one_or_none
from specivo_speech.store.rows import VendorCredentialRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import deployment_vendor_credentials, vendor_credentials


@dataclass(frozen=True)
class NewCredential:
    id: uuid.UUID
    vendor: str
    endpoint: str
    sealed_secret: str
    label: str | None = None
    region: str | None = None

    def __repr__(self) -> str:
        return f"NewCredential(id={self.id}, vendor={self.vendor})"


def _columns(table: Table) -> list:
    tenant = table.c.tenant_id if "tenant_id" in table.c else literal(None, Uuid(as_uuid=True)).label("tenant_id")
    return [
        table.c.id,
        tenant,
        table.c.vendor,
        table.c.label,
        table.c.endpoint,
        table.c.region,
        table.c.sealed_secret,
        table.c.created_at,
        table.c.updated_at,
    ]


def _values(new: NewCredential) -> dict:
    return {
        **identity(new.id),
        "vendor": new.vendor,
        "label": new.label,
        "endpoint": new.endpoint,
        "region": new.region,
        "sealed_secret": new.sealed_secret,
    }


# -- a tenant's own -----------------------------------------------------------------------


@tenant_scoped
def get_for_vendor(conn: Connection, tenant: TenantContext, vendor: str) -> VendorCredentialRow | None:
    stmt = select(*_columns(vendor_credentials)).where(
        vendor_credentials.c.tenant_id == tenant.tenant_id, vendor_credentials.c.vendor == vendor
    )
    return one_or_none(conn, stmt, VendorCredentialRow)


@tenant_scoped
def list_own(conn: Connection, tenant: TenantContext) -> list[VendorCredentialRow]:
    stmt = (
        select(*_columns(vendor_credentials))
        .where(vendor_credentials.c.tenant_id == tenant.tenant_id)
        .order_by(vendor_credentials.c.vendor)
    )
    return all_rows(conn, stmt, VendorCredentialRow)


@tenant_scoped
def put(conn: Connection, tenant: TenantContext, new: NewCredential) -> VendorCredentialRow:
    """Store the tenant's credential for ``new.vendor``, replacing one it had (the caller
    seals the secret for ``(tenant, new.id)``)."""
    conn.execute(
        delete(vendor_credentials).where(
            vendor_credentials.c.tenant_id == tenant.tenant_id, vendor_credentials.c.vendor == new.vendor
        )
    )
    conn.execute(insert(vendor_credentials).values(tenant_id=tenant.tenant_id, **_values(new)))
    found = get_for_vendor(conn, tenant, new.vendor)
    assert found is not None
    return found


@tenant_scoped
def delete_own(conn: Connection, tenant: TenantContext, credential_id: uuid.UUID) -> VendorCredentialRow | None:
    """Delete one of the tenant's credentials; the row it was, or None (not the tenant's)."""
    stmt = (
        delete(vendor_credentials)
        .where(vendor_credentials.c.tenant_id == tenant.tenant_id, vendor_credentials.c.id == credential_id)
        .returning(*_columns(vendor_credentials))
    )
    return one_or_none(conn, stmt, VendorCredentialRow)


# -- the deployment's ---------------------------------------------------------------------


@cross_tenant
def get_deployment(conn: Connection, vendor: str) -> VendorCredentialRow | None:
    stmt = select(*_columns(deployment_vendor_credentials)).where(deployment_vendor_credentials.c.vendor == vendor)
    return one_or_none(conn, stmt, VendorCredentialRow)


@cross_tenant
def list_deployment(conn: Connection) -> list[VendorCredentialRow]:
    stmt = select(*_columns(deployment_vendor_credentials)).order_by(deployment_vendor_credentials.c.vendor)
    return all_rows(conn, stmt, VendorCredentialRow)


@cross_tenant
def put_deployment(conn: Connection, new: NewCredential) -> VendorCredentialRow:
    """Store the deployment's credential for ``new.vendor``, replacing one it had (sealed
    for ``(None, new.id)``)."""
    conn.execute(delete(deployment_vendor_credentials).where(deployment_vendor_credentials.c.vendor == new.vendor))
    conn.execute(insert(deployment_vendor_credentials).values(**_values(new)))
    found = get_deployment(conn, new.vendor)
    assert found is not None
    return found


@cross_tenant
def delete_deployment(conn: Connection, vendor: str) -> bool:
    return changed(
        conn.execute(delete(deployment_vendor_credentials).where(deployment_vendor_credentials.c.vendor == vendor))
    )


# -- what a job uses ----------------------------------------------------------------------


@tenant_scoped
def effective(conn: Connection, tenant: TenantContext, vendor: str) -> VendorCredentialRow | None:
    """The credential a job of the tenant uses for ``vendor``: its own, else the
    deployment's, else None."""
    return get_for_vendor(conn, tenant, vendor) or get_deployment(conn, vendor)


@tenant_scoped
def vendors_with_credentials(conn: Connection, tenant: TenantContext) -> dict[str, str | None]:
    """Every vendor the tenant has a usable credential for, with that credential's region
    (its own wins over the deployment's)."""
    found = {row.vendor: row.region for row in list_deployment(conn)}
    found.update({row.vendor: row.region for row in list_own(conn, tenant)})
    return found
