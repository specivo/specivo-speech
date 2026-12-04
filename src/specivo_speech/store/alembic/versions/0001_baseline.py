"""Baseline: tenants, keys, files, jobs, events, transcripts, workers, usage, outbox.

Revision ID: 0001_baseline
Revises:

Until the first release is published this revision is edited in place together with
``store/tables.py``; a test compares the database it creates with the tables module
(constraints, indexes, defaults, storage options) and fails on any difference.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from specivo_speech.store.types import BigInt, JSONType, UTCDateTime, utcnow

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

UUID = sa.Uuid(as_uuid=True)


def _now_column(name: str) -> sa.Column:
    return sa.Column(name, UTCDateTime(), nullable=False, server_default=utcnow())


def _tenant_fk() -> sa.Column:
    return sa.Column(
        "tenant_id",
        UUID,
        sa.ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )


def _upgrade_tenants_and_keys() -> None:
    op.create_table(
        "tenants",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'active'")),
        sa.Column("policy", JSONType, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("quotas", JSONType, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("retention", JSONType, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("default_language", sa.Text, nullable=True),
        _now_column("created_at"),
        _now_column("updated_at"),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 100", name="name_length"),
        sa.CheckConstraint("status IN ('active', 'suspended', 'deleting', 'deleted')", name="status"),
    )
    op.create_index(
        "uq_tenants_name",
        "tenants",
        ["name"],
        unique=True,
        postgresql_where=sa.text("status <> 'deleted'"),
        sqlite_where=sa.text("status <> 'deleted'"),
    )
    op.create_table(
        "api_keys",
        sa.Column("id", UUID, primary_key=True),
        _tenant_fk(),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("prefix", sa.Text, nullable=False),
        sa.Column("key_hash", sa.Text, nullable=False),
        sa.Column("scopes", JSONType, nullable=False),
        sa.Column("local_only", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("allowed_cidrs", JSONType, nullable=True),
        sa.Column("rate_limits", JSONType, nullable=True),
        sa.Column("expires_at", UTCDateTime(), nullable=True),
        _now_column("created_at"),
        sa.Column("last_used_at", UTCDateTime(), nullable=True),
        sa.Column("revoked_at", UTCDateTime(), nullable=True),
        sa.UniqueConstraint("key_hash"),
        sa.UniqueConstraint("prefix"),
        sa.UniqueConstraint("tenant_id", "id"),
        sa.UniqueConstraint("tenant_id", "name"),
        sa.CheckConstraint("length(key_hash) = 64", name="key_hash_length"),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 100", name="name_length"),
    )


def _upgrade_files() -> None:
    op.create_table(
        "files",
        sa.Column("id", UUID, primary_key=True),
        _tenant_fk(),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'pending'")),
        sa.Column("role", sa.Text, nullable=False, server_default=sa.text("'source'")),
        sa.Column("blob_key", sa.Text, nullable=True),
        sa.Column("bytes", BigInt, nullable=True),
        sa.Column("sha256", sa.Text, nullable=True),
        sa.Column("media", JSONType, nullable=True),
        sa.Column("derived_from_id", UUID, nullable=True),
        sa.Column("filename", sa.Text, nullable=True),
        sa.Column("client_ref", sa.Text, nullable=True),
        sa.Column("metadata", JSONType, nullable=True),
        sa.Column("expires_at", UTCDateTime(), nullable=True),
        sa.Column("deleted_at", UTCDateTime(), nullable=True),
        _now_column("created_at"),
        _now_column("updated_at"),
        sa.UniqueConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "derived_from_id"],
            ["files.tenant_id", "files.id"],
            ondelete="RESTRICT",
            name="fk_files_tenant_id_derived_from_id_files",
        ),
        sa.CheckConstraint("status IN ('pending', 'ready', 'failed', 'deleted')", name="status"),
        sa.CheckConstraint("role IN ('source', 'converted', 'edited')", name="role"),
        sa.CheckConstraint("status <> 'ready' OR blob_key IS NOT NULL", name="ready_has_blob"),
        sa.CheckConstraint("(status = 'deleted') = (deleted_at IS NOT NULL)", name="deleted_at"),
        sa.CheckConstraint("client_ref IS NULL OR length(client_ref) <= 200", name="client_ref_length"),
    )
    op.create_index(
        "ix_files_tenant_id_derived_from_id",
        "files",
        ["tenant_id", "derived_from_id"],
        postgresql_where=sa.text("derived_from_id IS NOT NULL"),
        sqlite_where=sa.text("derived_from_id IS NOT NULL"),
    )


def _upgrade_jobs() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", UUID, primary_key=True),
        _tenant_fk(),
        sa.Column("key_id", UUID, nullable=True),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'queued'")),
        sa.Column("stage", sa.Text, nullable=True),
        sa.Column("pool", sa.Text, nullable=False, server_default=sa.text("'default'")),
        sa.Column("priority", sa.SmallInteger, nullable=False, server_default=sa.text("5")),
        sa.Column("request", JSONType, nullable=False),
        sa.Column("plan", JSONType, nullable=True),
        sa.Column("stages", JSONType, nullable=True),
        sa.Column("primary_model_id", sa.Text, nullable=True),
        sa.Column("input_file_id", UUID, nullable=True),
        sa.Column("progress", sa.REAL, nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default=sa.text("3")),
        _now_column("run_after"),
        sa.Column("claimed_by", UUID, nullable=True),
        sa.Column("lease_expires_at", UTCDateTime(), nullable=True),
        sa.Column("handbacks", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("lease_losses", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("cancel_requested", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("result", JSONType, nullable=True),
        sa.Column("error", JSONType, nullable=True),
        sa.Column("warnings", JSONType, nullable=True),
        sa.Column("client_ref", sa.Text, nullable=True),
        sa.Column("metadata", JSONType, nullable=True),
        _now_column("created_at"),
        _now_column("updated_at"),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.UniqueConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "key_id"],
            ["api_keys.tenant_id", "api_keys.id"],
            name="fk_jobs_tenant_id_key_id_api_keys",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "input_file_id"],
            ["files.tenant_id", "files.id"],
            ondelete="RESTRICT",
            name="fk_jobs_tenant_id_input_file_id_files",
        ),
        sa.CheckConstraint("type IN ('transcription', 'conversion', 'edit')", name="type"),
        sa.CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')", name="status"),
        sa.CheckConstraint("priority BETWEEN 0 AND 9", name="priority"),
        sa.CheckConstraint("(status = 'running') = (claimed_by IS NOT NULL)", name="claimed_while_running"),
        sa.CheckConstraint("(status = 'running') = (lease_expires_at IS NOT NULL)", name="lease_while_running"),
        sa.CheckConstraint(
            "(status IN ('succeeded', 'failed', 'cancelled')) = (finished_at IS NOT NULL)", name="finished_at"
        ),
        sa.CheckConstraint("attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts", name="attempts"),
        sa.CheckConstraint("client_ref IS NULL OR length(client_ref) <= 200", name="client_ref_length"),
    )
    # Free space on each page for HOT updates of lease, stage and progress (no index
    # on those columns, see store/tables.py).
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE jobs SET (fillfactor = 85)")
    op.create_index(
        "ix_jobs_claim",
        "jobs",
        ["pool", sa.text("priority DESC"), "id"],
        postgresql_where=sa.text("status = 'queued'"),
        sqlite_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_jobs_running",
        "jobs",
        ["tenant_id"],
        postgresql_where=sa.text("status = 'running'"),
        sqlite_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "ix_jobs_tenant_id_input_file_id",
        "jobs",
        ["tenant_id", "input_file_id"],
        postgresql_where=sa.text("input_file_id IS NOT NULL"),
        sqlite_where=sa.text("input_file_id IS NOT NULL"),
    )


def _upgrade_job_children() -> None:
    op.create_table(
        "job_events",
        sa.Column("id", BigInt, sa.Identity(), primary_key=True),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("job_id", UUID, nullable=False),
        _now_column("at"),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("data", JSONType, nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_id"],
            ["jobs.tenant_id", "jobs.id"],
            ondelete="CASCADE",
            name="fk_job_events_tenant_id_job_id_jobs",
        ),
        sa.CheckConstraint("length(kind) BETWEEN 1 AND 64", name="kind_length"),
    )
    op.create_index("ix_job_events_tenant_id_job_id_id", "job_events", ["tenant_id", "job_id", "id"])
    op.create_table(
        "transcripts",
        sa.Column("id", UUID, primary_key=True),
        _tenant_fk(),
        sa.Column("job_id", UUID, nullable=False),
        sa.Column("blob_key", sa.Text, nullable=False),
        sa.Column("bytes", BigInt, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("format_version", sa.SmallInteger, nullable=False),
        sa.Column("languages", JSONType, nullable=True),
        sa.Column("duration_ms", BigInt, nullable=True),
        sa.Column("segment_count", sa.Integer, nullable=True),
        sa.Column("complete", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("expires_at", UTCDateTime(), nullable=True),
        _now_column("created_at"),
        sa.UniqueConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_id"],
            ["jobs.tenant_id", "jobs.id"],
            ondelete="CASCADE",
            name="fk_transcripts_tenant_id_job_id_jobs",
        ),
    )
    op.create_index("ix_transcripts_tenant_id_job_id", "transcripts", ["tenant_id", "job_id"])


def _upgrade_operations() -> None:
    op.create_table(
        "workers",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("pool", sa.Text, nullable=True),
        sa.Column("host", sa.Text, nullable=False),
        sa.Column("version", sa.Text, nullable=False),
        sa.Column("devices", JSONType, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("models", JSONType, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("current_job_id", UUID, nullable=True),
        _now_column("started_at"),
        _now_column("heartbeat_at"),
        sa.CheckConstraint("kind IN ('inference', 'media', 'housekeeper', 'realtime', 'local')", name="kind"),
        sa.CheckConstraint(
            "state IN ('starting', 'loading', 'idle', 'busy', 'draining', 'stopped', 'error')", name="state"
        ),
    )
    op.create_table(
        "usage_records",
        sa.Column("id", BigInt, sa.Identity(), primary_key=True),
        _tenant_fk(),
        sa.Column("key_id", UUID, nullable=True),
        sa.Column("job_id", UUID, nullable=True),
        _now_column("at"),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("model_id", sa.Text, nullable=True),
        sa.Column("location", sa.Text, nullable=False, server_default=sa.text("'local'")),
        sa.Column("vendor", sa.Text, nullable=True),
        sa.Column("audio_ms", BigInt, nullable=False, server_default=sa.text("0")),
        sa.Column("compute_ms", BigInt, nullable=False, server_default=sa.text("0")),
        sa.Column("device", sa.Text, nullable=True),
        sa.Column("bytes_in", BigInt, nullable=True),
        sa.Column("bytes_out", BigInt, nullable=True),
        sa.Column("cost_micros", BigInt, nullable=True),
        sa.Column("currency", sa.Text, nullable=True),
        sa.Column("cost_estimated", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.CheckConstraint("location IN ('local', 'remote')", name="location"),
        sa.CheckConstraint("currency IS NULL OR length(currency) = 3", name="currency"),
    )
    op.create_index("ix_usage_records_tenant_id_at", "usage_records", ["tenant_id", "at"])
    op.create_table(
        "outbox_events",
        sa.Column("id", UUID, primary_key=True),
        _tenant_fk(),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("subject_id", UUID, nullable=True),
        sa.Column("payload", JSONType, nullable=False),
        _now_column("created_at"),
        sa.Column("dispatched_at", UTCDateTime(), nullable=True),
        sa.UniqueConstraint("tenant_id", "id"),
    )
    op.create_index(
        "ix_outbox_events_undispatched",
        "outbox_events",
        ["id"],
        postgresql_where=sa.text("dispatched_at IS NULL"),
        sqlite_where=sa.text("dispatched_at IS NULL"),
    )


def upgrade() -> None:
    _upgrade_tenants_and_keys()
    _upgrade_files()
    _upgrade_jobs()
    _upgrade_job_children()
    _upgrade_operations()


def downgrade() -> None:
    for table in (
        "outbox_events",
        "usage_records",
        "workers",
        "transcripts",
        "job_events",
        "jobs",
        "files",
        "api_keys",
        "tenants",
    ):
        op.drop_table(table)
