"""Retention: expiry of job records, transcript tombstones, receipts of every deletion.

Revision ID: 0004_retention
Revises: 0003_deletion_receipts

- ``files.keep_after_use_secs``: an upload kept this long after its last job ended;
  ``ix_files_expires_at`` and ``ix_files_deleted_at`` for the housekeeper's sweeps.
- ``jobs.retain_secs`` and ``jobs.expires_at`` (a job's record expires that long after
  it ended), with ``ix_jobs_expires_at`` and ``ck_jobs_expires_at`` (only an ended job
  has one).
- ``transcripts.deleted_at`` and ``deleted_by``: a deleted transcript stays as a
  tombstone with its job; ``ix_transcripts_expires_at``.
- ``tenants.purge_settled``: a purged tenant is checked again for rows of requests that
  were in flight until this is set (tenants deleted before: set).
- ``deletion_receipts``: ``transcript_ids, ``job_ids``, ``counts``, and the causes
  ``expiry`` and ``purge``.

Existing rows: nothing is backfilled. Files, transcripts and jobs stored before keep
their ``expires_at`` (null: kept until deleted) and are never expired by the sweeps;
only data stored after the upgrade gets an expiry. Existing receipts get empty
``transcript_ids`` and ``job_ids``.

The downgrade refuses while a tenant is being purged (the older code has no purge). It
removes what the older schema cannot hold: receipts of the new causes,
and transcript tombstones (their content is gone already), then drops the columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_retention"
down_revision = "0003_deletion_receipts"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")
JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

_OLD_CAUSES = "cause IN ('api', 'delete_source', 'retention', 'job_delete')"
_NEW_CAUSES = "cause IN ('api', 'delete_source', 'retention', 'job_delete', 'expiry', 'purge')"


def upgrade() -> None:
    op.add_column("files", sa.Column("keep_after_use_secs", BIGINT, nullable=True))
    op.create_index(
        op.f("ix_files_expires_at"),
        "files",
        ["expires_at"],
        postgresql_where=sa.text("status <> 'deleted' AND expires_at IS NOT NULL"),
        sqlite_where=sa.text("status <> 'deleted' AND expires_at IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_files_deleted_at"),
        "files",
        ["deleted_at"],
        postgresql_where=sa.text("status = 'deleted'"),
        sqlite_where=sa.text("status = 'deleted'"),
    )
    op.add_column("tenants", sa.Column("purge_settled", sa.Boolean, nullable=False, server_default=sa.text("false")))
    tenants = sa.table("tenants", sa.column("status", sa.Text), sa.column("purge_settled", sa.Boolean))
    op.execute(tenants.update().where(tenants.c.status == "deleted").values(purge_settled=True))
    op.add_column("jobs", sa.Column("retain_secs", BIGINT, nullable=True))
    op.add_column("jobs", sa.Column("expires_at", TIMESTAMP, nullable=True))
    op.create_index(
        op.f("ix_jobs_expires_at"),
        "jobs",
        ["expires_at"],
        postgresql_where=sa.text("expires_at IS NOT NULL"),
        sqlite_where=sa.text("expires_at IS NOT NULL"),
    )
    op.create_check_constraint(op.f("ck_jobs_expires_at"), "jobs", "expires_at IS NULL OR finished_at IS NOT NULL")
    op.add_column("transcripts", sa.Column("deleted_at", TIMESTAMP, nullable=True))
    op.add_column("transcripts", sa.Column("deleted_by", sa.Text, nullable=True))
    op.create_check_constraint(
        op.f("ck_transcripts_deleted_by"), "transcripts", "deleted_by IS NULL OR deleted_by IN ('expiry', 'api')"
    )
    op.create_check_constraint(
        op.f("ck_transcripts_deleted_at"), "transcripts", "(deleted_at IS NULL) = (deleted_by IS NULL)"
    )
    op.create_index(
        op.f("ix_transcripts_expires_at"),
        "transcripts",
        ["expires_at"],
        postgresql_where=sa.text("deleted_at IS NULL AND expires_at IS NOT NULL"),
        sqlite_where=sa.text("deleted_at IS NULL AND expires_at IS NOT NULL"),
    )
    op.add_column(
        "deletion_receipts", sa.Column("transcript_ids", JSON, nullable=False, server_default=sa.text("'[]'"))
    )
    op.add_column("deletion_receipts", sa.Column("job_ids", JSON, nullable=False, server_default=sa.text("'[]'")))
    op.add_column("deletion_receipts", sa.Column("counts", JSON, nullable=True))
    op.drop_constraint(op.f("ck_deletion_receipts_cause"), "deletion_receipts", type_="check")
    op.create_check_constraint(op.f("ck_deletion_receipts_cause"), "deletion_receipts", _NEW_CAUSES)


def downgrade() -> None:
    tenants = sa.table("tenants", sa.column("status", sa.Text))
    purging = op.get_bind().execute(
        sa.select(sa.func.count()).select_from(tenants).where(tenants.c.status == "deleting")
    )
    if purging.scalar_one():
        # The older code has no purge: such a tenant would stay half deleted for good.
        raise RuntimeError("A tenant is being purged: let the housekeeper finish (or set it active) before downgrading")
    receipts = sa.table("deletion_receipts", sa.column("cause", sa.Text))
    op.execute(receipts.delete().where(receipts.c.cause.in_(("expiry", "purge"))))
    op.drop_constraint(op.f("ck_deletion_receipts_cause"), "deletion_receipts", type_="check")
    op.create_check_constraint(op.f("ck_deletion_receipts_cause"), "deletion_receipts", _OLD_CAUSES)
    op.drop_column("deletion_receipts", "counts")
    op.drop_column("deletion_receipts", "job_ids")
    op.drop_column("deletion_receipts", "transcript_ids")
    transcripts = sa.table("transcripts", sa.column("deleted_at", TIMESTAMP))
    op.execute(transcripts.delete().where(transcripts.c.deleted_at.is_not(None)))
    op.drop_index(op.f("ix_transcripts_expires_at"), table_name="transcripts")
    op.drop_constraint(op.f("ck_transcripts_deleted_at"), "transcripts", type_="check")
    op.drop_constraint(op.f("ck_transcripts_deleted_by"), "transcripts", type_="check")
    op.drop_column("transcripts", "deleted_by")
    op.drop_column("transcripts", "deleted_at")
    op.drop_constraint(op.f("ck_jobs_expires_at"), "jobs", type_="check")
    op.drop_index(op.f("ix_jobs_expires_at"), table_name="jobs")
    op.drop_column("jobs", "expires_at")
    op.drop_column("jobs", "retain_secs")
    op.drop_index(op.f("ix_files_deleted_at"), table_name="files")
    op.drop_index(op.f("ix_files_expires_at"), table_name="files")
    op.drop_column("files", "keep_after_use_secs")
    op.drop_column("tenants", "purge_settled")
