"""Webhook routing: a job's endpoint, the tenant's default endpoint, file expiry notices.

Revision ID: 0008_webhook_routing
Revises: 0007_audit_log

- ``jobs.webhook_endpoint_id``: the endpoint a job's events go to (the request's
  ``webhook_endpoint_id``); null: the tenant's default endpoint, else every subscribed
  one. No foreign key and no index.
- ``webhook_endpoints.is_default`` with ``uq_webhook_endpoints_default`` (at most one
  default endpoint per tenant).
- ``outbox_events.endpoint_id``: the endpoint an event goes to when its writer knows it
  (``job.deleted``). No foreign key and no index.
- ``files.expiry_notice_for``: the ``expires_at`` a ``file.expiring`` event was written for.

Existing rows: jobs name no endpoint and no endpoint is the default, so events go to
every subscribed endpoint as before. Nothing is backfilled. The downgrade drops the
columns and the index.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_webhook_routing"
down_revision = "0007_audit_log"
branch_labels = None
depends_on = None

UUID = sa.Uuid(as_uuid=True)
TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")


def upgrade() -> None:
    op.add_column("jobs", sa.Column("webhook_endpoint_id", UUID, nullable=True))
    op.add_column(
        "webhook_endpoints", sa.Column("is_default", sa.Boolean, nullable=False, server_default=sa.text("false"))
    )
    op.create_index(
        op.f("uq_webhook_endpoints_default"),
        "webhook_endpoints",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_default"),
        sqlite_where=sa.text("is_default"),
    )
    op.add_column("outbox_events", sa.Column("endpoint_id", UUID, nullable=True))
    op.add_column("files", sa.Column("expiry_notice_for", TIMESTAMP, nullable=True))


def downgrade() -> None:
    op.drop_column("files", "expiry_notice_for")
    op.drop_column("outbox_events", "endpoint_id")
    op.drop_index(op.f("uq_webhook_endpoints_default"), table_name="webhook_endpoints")
    op.drop_column("webhook_endpoints", "is_default")
    op.drop_column("jobs", "webhook_endpoint_id")
