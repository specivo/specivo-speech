"""Fetch by URL: one work item per file created from a URL.

Revision ID: 0010_url_fetches
Revises: 0009_worker_encoders

Adds ``url_fetches``: the file's id, the URL sealed with ``SPEECH_SECRET_KEY`` (cleared
when the fetch ends), its host, the status (``pending``, ``succeeded``, ``failed``), the
attempts with a lease like ``webhook_deliveries``, and the last error. Its rows go with their
file (``ON DELETE CASCADE`` on ``(tenant_id, id)``).

Existing rows: none (a new table); nothing is backfilled. The downgrade drops the table
(and with it every fetch not yet done: those files stay ``pending`` until their expiry or a
delete).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_url_fetches"
down_revision = "0009_worker_encoders"
branch_labels = None
depends_on = None

UUID = sa.Uuid(as_uuid=True)
TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")


def _now() -> sa.TextClause:
    if op.get_bind().dialect.name == "sqlite":
        return sa.text("(strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')")
    return sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "url_fetches",
        sa.Column("id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("sealed_url", sa.Text, nullable=True),
        sa.Column("host", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", TIMESTAMP, nullable=False, server_default=_now()),
        sa.Column("lease_token", UUID, nullable=True),
        sa.Column("lease_expires_at", TIMESTAMP, nullable=True),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("last_status_code", sa.SmallInteger, nullable=True),
        sa.Column("finished_at", TIMESTAMP, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("updated_at", TIMESTAMP, nullable=False, server_default=_now()),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_url_fetches_tenant_id_id")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "id"],
            ["files.tenant_id", "files.id"],
            ondelete="CASCADE",
            name=op.f("fk_url_fetches_tenant_id_id_files"),
        ),
        sa.CheckConstraint("status IN ('pending', 'succeeded', 'failed')", name=op.f("ck_url_fetches_status")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_url_fetches_attempts")),
        sa.CheckConstraint("(status = 'pending') = (finished_at IS NULL)", name=op.f("ck_url_fetches_finished_at")),
        sa.CheckConstraint("status = 'pending' OR sealed_url IS NULL", name=op.f("ck_url_fetches_sealed_url_cleared")),
        sa.CheckConstraint("(lease_token IS NULL) = (lease_expires_at IS NULL)", name=op.f("ck_url_fetches_lease")),
        sa.CheckConstraint("length(host) BETWEEN 1 AND 255", name=op.f("ck_url_fetches_host_length")),
        sa.CheckConstraint(
            "last_error IS NULL OR length(last_error) <= 64", name=op.f("ck_url_fetches_last_error_length")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_url_fetches")),
    )
    op.create_index(
        op.f("ix_url_fetches_due"),
        "url_fetches",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_url_fetches_due"), table_name="url_fetches")
    op.drop_table("url_fetches")
