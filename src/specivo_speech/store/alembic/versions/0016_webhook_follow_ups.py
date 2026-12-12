"""The bucket of webhook sends and a file's own choice of expiry notices.

Revision ID: 0016_webhook_follow_ups
Revises: 0015_audit_hardening

- ``webhook_send_buckets``: one row per tenant that called `test` or `redeliver`, the bucket
  of ``WEBHOOK_SENDS_PER_MINUTE``. Starts empty; the downgrade drops it.
- ``files.notify_before_expiry``: whether the file gets a ``file.expiring`` event. True for the
  files already there. The downgrade drops it: every file then gets the event again.

Locks (PostgreSQL): adding the column takes ``files`` exclusively for a moment. Its default is
a constant, so no row is written, however large the table.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_webhook_follow_ups"
down_revision = "0015_audit_hardening"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")


def upgrade() -> None:
    op.create_table(
        "webhook_send_buckets",
        sa.Column("tenant_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("full_at", TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f("pk_webhook_send_buckets")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_webhook_send_buckets_tenant_id_tenants"), ondelete="RESTRICT"
        ),
    )
    op.add_column(
        "files", sa.Column("notify_before_expiry", sa.Boolean(), nullable=False, server_default=sa.text("true"))
    )


def downgrade() -> None:
    op.drop_column("files", "notify_before_expiry")
    op.drop_table("webhook_send_buckets")
