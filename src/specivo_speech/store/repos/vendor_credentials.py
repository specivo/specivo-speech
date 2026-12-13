"""Vendor credentials of remote engines (added in 0.4.0).

A tenant's own credential (``vendor_credentials``, one per vendor) wins over the
deployment's (``deployment_vendor_credentials``, one per vendor, the operator's) when the
tenant may use credentials of its own (``own``: ``tenants.policy["remote_own_credentials"]``).
Which one a job uses is decided at its submit (``by_vendor``) and recorded with it; its
worker looks only in that scope (``of_scope``).
The secret arrives sealed (``net.vendor_credentials.seal``) and only ``of_scope`` reads it
back, still sealed, for a worker to open for one job; every other read leaves it out (the
API's role cannot read that column). Storing one for a vendor that has one replaces it in
one statement (a new id; ``INSERT ... ON CONFLICT DO UPDATE``). Nothing here logs.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, String, Table, Uuid, delete, literal, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, changed, identity, one_or_none, upsert_insert
from specivo_speech.store.rows import VendorCredentialRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import deployment_vendor_credentials, vendor_credentials
from specivo_speech.store.types import utcnow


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


_META = ("id", "vendor", "label", "endpoint", "region", "created_at", "updated_at")


def _columns(table: Table, *, sealed: bool = False) -> list:
    """The row's columns; the sealed secret only when ``sealed`` (else a NULL)."""
    tenant = table.c.tenant_id if "tenant_id" in table.c else literal(None, Uuid(as_uuid=True)).label("tenant_id")
    secret = table.c.sealed_secret if sealed else literal(None, String()).label("sealed_secret")
    return [tenant, secret, *(table.c[name] for name in _META)]


def _values(new: NewCredential) -> dict:
    return {
        **identity(new.id),
        "vendor": new.vendor,
        "label": new.label,
        "endpoint": new.endpoint,
        "region": new.region,
        "sealed_secret": new.sealed_secret,
    }


def _upsert(conn: Connection, table: Table, values: dict, conflict: list[str]) -> VendorCredentialRow:
    """Insert, or replace the vendor's credential in the same statement (a new credential:
    its id and ``created_at``; ``updated_at`` now), so two at once never collide."""
    # The new values again, not ``excluded.*``: reading ``excluded`` needs SELECT on those
    # columns, and the API's role may not read ``sealed_secret``.
    replaced = {name: values[name] for name in ("id", "created_at", "label", "endpoint", "region", "sealed_secret")}
    stmt = (
        upsert_insert(conn)(table)
        .values(**values)
        .on_conflict_do_update(index_elements=conflict, set_={**replaced, "updated_at": utcnow()})
        .returning(*_columns(table))
    )
    row = one_or_none(conn, stmt, VendorCredentialRow)
    assert row is not None
    return row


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
    """Store the tenant's credential for ``new.vendor``, replacing one it had; the row
    without its secret. The caller seals the secret."""
    values = {"tenant_id": tenant.tenant_id, **_values(new)}
    return _upsert(conn, vendor_credentials, values, ["tenant_id", "vendor"])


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
    """Store the deployment's credential for ``new.vendor``, replacing one it had."""
    return _upsert(conn, deployment_vendor_credentials, _values(new), ["vendor"])


@cross_tenant
def delete_deployment(conn: Connection, vendor: str) -> bool:
    return changed(
        conn.execute(delete(deployment_vendor_credentials).where(deployment_vendor_credentials.c.vendor == vendor))
    )


# -- what a job uses ----------------------------------------------------------------------


def _one(conn: Connection, table: Table, *where: Any, sealed: bool) -> VendorCredentialRow | None:
    return one_or_none(conn, select(*_columns(table, sealed=sealed)).where(*where), VendorCredentialRow)


@tenant_scoped
def of_scope(
    conn: Connection, tenant: TenantContext, vendor: str, scope: str, *, sealed: bool = False
) -> VendorCredentialRow | None:
    """The credential for ``vendor`` in one ``scope``: the tenant's own (``tenant``) or the
    deployment's (``deployment``), or None; never the other one instead. ``sealed``: with the
    sealed secret (the worker's read; the API's role cannot)."""
    if scope == "tenant":
        own = vendor_credentials
        return _one(conn, own, own.c.tenant_id == tenant.tenant_id, own.c.vendor == vendor, sealed=sealed)
    if scope == "deployment":
        table = deployment_vendor_credentials
        return _one(conn, table, table.c.vendor == vendor, sealed=sealed)
    raise ValueError(f"unknown credential scope: {scope}")


@tenant_scoped
def by_vendor(conn: Connection, tenant: TenantContext, *, own: bool) -> dict[str, VendorCredentialRow]:
    """The credential per vendor a job submitted now would use, without secrets: the tenant's
    own (when ``own``: the tenant may use credentials of its own), else the deployment's."""
    found = {row.vendor: row for row in list_deployment(conn)}
    if own:
        found.update({row.vendor: row for row in list_own(conn, tenant)})
    return found
