"""Remote engines: vendor credentials, the key's remote permission, the vendor's request id.

Revision ID: 0011_remote_engines
Revises: 0010_url_fetches

Adds ``vendor_credentials`` (a tenant's own, one per vendor) and
``deployment_vendor_credentials`` (the operator's, one per vendor): vendor key, label,
endpoint, region and the secret sealed with a key derived from ``SPEECH_SECRET_KEY``. Adds
``api_keys.remote_allowed`` (false), ``usage_records.vendor_request_id`` and
``usage_records.call_failed`` (false).

Existing rows: every key gets ``remote_allowed = false`` (no key sends audio out until the
operator allows it); usage records get no request id and are not failed calls. The
downgrade drops the two tables (their credentials are lost: add them again after an
upgrade) and the three columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_remote_engines"
down_revision = "0010_url_fetches"
branch_labels = None
depends_on = None

UUID = sa.Uuid(as_uuid=True)
TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")


def _now() -> sa.TextClause:
    if op.get_bind().dialect.name == "sqlite":
        return sa.text("(strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')")
    return sa.text("now()")


def _credential_columns(table: str) -> list:
    return [
        sa.Column("vendor", sa.Text, nullable=False),
        sa.Column("label", sa.Text, nullable=True),
        sa.Column("endpoint", sa.Text, nullable=False),
        sa.Column("region", sa.Text, nullable=True),
        sa.Column("sealed_secret", sa.Text, nullable=False),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("updated_at", TIMESTAMP, nullable=False, server_default=_now()),
        sa.CheckConstraint("length(vendor) BETWEEN 1 AND 40", name=op.f(f"ck_{table}_vendor_length")),
        sa.CheckConstraint("label IS NULL OR length(label) <= 100", name=op.f(f"ck_{table}_label_length")),
        sa.CheckConstraint("length(endpoint) BETWEEN 1 AND 2048", name=op.f(f"ck_{table}_endpoint_length")),
        sa.CheckConstraint("region IS NULL OR length(region) BETWEEN 1 AND 40", name=op.f(f"ck_{table}_region_length")),
    ]


def upgrade() -> None:
    op.create_table(
        "vendor_credentials",
        sa.Column("id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        *_credential_columns("vendor_credentials"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            ondelete="RESTRICT",
            name=op.f("fk_vendor_credentials_tenant_id_tenants"),
        ),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_vendor_credentials_tenant_id_id")),
        sa.UniqueConstraint("tenant_id", "vendor", name=op.f("uq_vendor_credentials_tenant_id_vendor")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vendor_credentials")),
    )
    op.create_table(
        "deployment_vendor_credentials",
        sa.Column("id", UUID, nullable=False),
        *_credential_columns("deployment_vendor_credentials"),
        sa.UniqueConstraint("vendor", name=op.f("uq_deployment_vendor_credentials_vendor")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployment_vendor_credentials")),
    )
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("remote_allowed", sa.Boolean, nullable=False, server_default=sa.text("false")))
    with op.batch_alter_table("usage_records") as batch:
        batch.add_column(sa.Column("vendor_request_id", sa.Text, nullable=True))
        batch.add_column(sa.Column("call_failed", sa.Boolean, nullable=False, server_default=sa.text("false")))
        batch.create_check_constraint(
            op.f("ck_usage_records_vendor_request_id_length"),
            "vendor_request_id IS NULL OR length(vendor_request_id) <= 128",
        )


def downgrade() -> None:
    with op.batch_alter_table("usage_records") as batch:
        batch.drop_constraint(op.f("ck_usage_records_vendor_request_id_length"), type_="check")
        batch.drop_column("call_failed")
        batch.drop_column("vendor_request_id")
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("remote_allowed")
    op.drop_table("deployment_vendor_credentials")
    op.drop_table("vendor_credentials")
