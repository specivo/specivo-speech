"""Deletion receipts: what a deletion removed, kept after the content is gone.

Revision ID: 0003_deletion_receipts
Revises: 0002_webhooks

Adds ``deletion_receipts``: one row per deletion of a file (by the API, an edit's
``delete_source``, a job's source retention, or the deletion of a job's outputs) with
the ids of the files marked deleted, how many blobs were to be removed and how many
were, and when. Files deleted before it lose their name, client reference, metadata
and checksum, as every deletion from now on does (``files`` keeps its columns).

Self-contained like the baseline: frozen column types, every constraint named in full.
The downgrade drops the table (and every receipt); the scrubbed values stay gone.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_deletion_receipts"
down_revision = "0002_webhooks"
branch_labels = None
depends_on = None

UUID = sa.Uuid(as_uuid=True)
TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")
JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "deletion_receipts",
        sa.Column("id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("cause", sa.Text, nullable=False),
        sa.Column("key_id", UUID, nullable=True),
        sa.Column("job_id", UUID, nullable=True),
        sa.Column("file_ids", JSON, nullable=False),
        sa.Column("blobs", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("blobs_removed", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("completed_at", TIMESTAMP, nullable=True),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_deletion_receipts_tenant_id_id")),
        sa.CheckConstraint(
            "cause IN ('api', 'delete_source', 'retention', 'job_delete')", name=op.f("ck_deletion_receipts_cause")
        ),
        sa.CheckConstraint(
            "blobs >= 0 AND blobs_removed >= 0 AND blobs_removed <= blobs", name=op.f("ck_deletion_receipts_blobs")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deletion_receipts")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], ondelete="RESTRICT", name=op.f("fk_deletion_receipts_tenant_id_tenants")
        ),
    )
    _scrub_tombstones()


def _scrub_tombstones() -> None:
    files = sa.table(
        "files",
        sa.column("status", sa.String),
        sa.column("filename", sa.String),
        sa.column("client_ref", sa.String),
        sa.column("metadata", JSON),
        sa.column("sha256", sa.String),
    )
    op.execute(
        files.update()
        .where(files.c.status == "deleted")
        .values(filename=sa.null(), client_ref=sa.null(), metadata=sa.null(), sha256=sa.null())
    )


def downgrade() -> None:
    op.drop_table("deletion_receipts")
