"""Baseline: tenants, keys, files, jobs, events, transcripts, workers, usage, outbox,
idempotency keys.

Revision ID: 0001_baseline
Revises:

Until the first release is published this revision is edited in place together with
``store/tables.py``; a test compares the database it creates with the tables module
(constraints, indexes, defaults, storage options) and fails on any difference.

Self-contained on purpose: the column types are frozen here (not imported from
``store.types``) and every constraint is named in full (``op.f``), so a later change to
the application's types or naming convention never changes what this revision does.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

# The storage types of this revision (store/types.py as it was): timestamptz and jsonb
# on PostgreSQL; fixed-width UTC text and JSON text on SQLite.
UUID = sa.Uuid(as_uuid=True)
TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")
JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def _now() -> sa.TextClause:
    """The database's current time, in the storage format of TIMESTAMP."""
    if op.get_bind().dialect.name == "sqlite":
        return sa.text("(strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')")
    return sa.text("now()")


def _now_column(name: str) -> sa.Column:
    return sa.Column(name, TIMESTAMP, nullable=False, server_default=_now())


def _pk(table: str) -> sa.PrimaryKeyConstraint:
    return sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}"))


def _tenant_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"], ["tenants.id"], ondelete="RESTRICT", name=op.f(f"fk_{table}_tenant_id_tenants")
    )


def _tenant_id() -> sa.Column:
    return sa.Column("tenant_id", UUID, nullable=False)


def _upgrade_tenants_and_keys() -> None:
    op.create_table(
        "tenants",
        sa.Column("id", UUID, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'active'")),
        sa.Column("policy", JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("quotas", JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("retention", JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("default_language", sa.Text, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        _now_column("updated_at"),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 100", name=op.f("ck_tenants_name_length")),
        sa.CheckConstraint("status IN ('active', 'suspended', 'deleting', 'deleted')", name=op.f("ck_tenants_status")),
        _pk("tenants"),
    )
    op.create_index(
        op.f("uq_tenants_name"),
        "tenants",
        ["name"],
        unique=True,
        postgresql_where=sa.text("status <> 'deleted'"),
        sqlite_where=sa.text("status <> 'deleted'"),
    )
    op.create_table(
        "api_keys",
        sa.Column("id", UUID, nullable=False),
        _tenant_id(),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("prefix", sa.Text, nullable=False),
        sa.Column("key_hash", sa.Text, nullable=False),
        sa.Column("scopes", JSON, nullable=False),
        sa.Column("local_only", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("allowed_cidrs", JSON, nullable=True),
        sa.Column("rate_limits", JSON, nullable=True),
        sa.Column("expires_at", TIMESTAMP, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("last_used_at", TIMESTAMP, nullable=True),
        sa.Column("revoked_at", TIMESTAMP, nullable=True),
        sa.UniqueConstraint("key_hash", name=op.f("uq_api_keys_key_hash")),
        sa.UniqueConstraint("prefix", name=op.f("uq_api_keys_prefix")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_api_keys_tenant_id_id")),
        sa.UniqueConstraint("tenant_id", "name", name=op.f("uq_api_keys_tenant_id_name")),
        sa.CheckConstraint("length(key_hash) = 64", name=op.f("ck_api_keys_key_hash_length")),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 100", name=op.f("ck_api_keys_name_length")),
        _pk("api_keys"),
        _tenant_fk("api_keys"),
    )


def _upgrade_files() -> None:
    op.create_table(
        "files",
        sa.Column("id", UUID, nullable=False),
        _tenant_id(),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'pending'")),
        sa.Column("role", sa.Text, nullable=False, server_default=sa.text("'source'")),
        sa.Column("blob_key", sa.Text, nullable=True),
        sa.Column("bytes", BIGINT, nullable=True),
        sa.Column("sha256", sa.Text, nullable=True),
        sa.Column("media", JSON, nullable=True),
        sa.Column("derived_from_id", UUID, nullable=True),
        sa.Column("filename", sa.Text, nullable=True),
        sa.Column("client_ref", sa.Text, nullable=True),
        sa.Column("metadata", JSON, nullable=True),
        sa.Column("expires_at", TIMESTAMP, nullable=True),
        sa.Column("deleted_at", TIMESTAMP, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        _now_column("updated_at"),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_files_tenant_id_id")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "derived_from_id"],
            ["files.tenant_id", "files.id"],
            ondelete="RESTRICT",
            name=op.f("fk_files_tenant_id_derived_from_id_files"),
        ),
        sa.CheckConstraint("status IN ('pending', 'ready', 'failed', 'deleted')", name=op.f("ck_files_status")),
        sa.CheckConstraint("role IN ('source', 'recognition', 'converted', 'edited')", name=op.f("ck_files_role")),
        sa.CheckConstraint("status <> 'ready' OR blob_key IS NOT NULL", name=op.f("ck_files_ready_has_blob")),
        sa.CheckConstraint("(status = 'deleted') = (deleted_at IS NOT NULL)", name=op.f("ck_files_deleted_at")),
        sa.CheckConstraint("client_ref IS NULL OR length(client_ref) <= 200", name=op.f("ck_files_client_ref_length")),
        _pk("files"),
        _tenant_fk("files"),
    )
    op.create_index(
        op.f("ix_files_tenant_id_derived_from_id"),
        "files",
        ["tenant_id", "derived_from_id"],
        postgresql_where=sa.text("derived_from_id IS NOT NULL"),
        sqlite_where=sa.text("derived_from_id IS NOT NULL"),
    )
    op.create_index(
        op.f("uq_files_recognition_copy"),
        "files",
        ["tenant_id", "derived_from_id"],
        unique=True,
        postgresql_where=sa.text("role = 'recognition' AND status <> 'deleted'"),
        sqlite_where=sa.text("role = 'recognition' AND status <> 'deleted'"),
    )
    op.create_index(
        op.f("ix_files_tenant_id_client_ref_id"),
        "files",
        ["tenant_id", "client_ref", "id"],
        postgresql_where=sa.text("client_ref IS NOT NULL"),
        sqlite_where=sa.text("client_ref IS NOT NULL"),
    )


def _upgrade_jobs() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", UUID, nullable=False),
        _tenant_id(),
        sa.Column("key_id", UUID, nullable=True),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'queued'")),
        sa.Column("stage", sa.Text, nullable=True),
        sa.Column("pool", sa.Text, nullable=False, server_default=sa.text("'media'")),
        sa.Column("priority", sa.SmallInteger, nullable=False, server_default=sa.text("5")),
        sa.Column("request", JSON, nullable=False),
        sa.Column("plan", JSON, nullable=True),
        sa.Column("stages", JSON, nullable=True),
        sa.Column("primary_model_id", sa.Text, nullable=True),
        sa.Column("input_file_id", UUID, nullable=True),
        sa.Column("progress", sa.REAL, nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default=sa.text("3")),
        _now_column("run_after"),
        sa.Column("claimed_by", UUID, nullable=True),
        sa.Column("lease_expires_at", TIMESTAMP, nullable=True),
        sa.Column("handbacks", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("lease_losses", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("handovers", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("cancel_requested", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("result", JSON, nullable=True),
        sa.Column("error", JSON, nullable=True),
        sa.Column("warnings", JSON, nullable=True),
        sa.Column("client_ref", sa.Text, nullable=True),
        sa.Column("metadata", JSON, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        _now_column("updated_at"),
        sa.Column("started_at", TIMESTAMP, nullable=True),
        sa.Column("finished_at", TIMESTAMP, nullable=True),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_jobs_tenant_id_id")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "key_id"],
            ["api_keys.tenant_id", "api_keys.id"],
            name=op.f("fk_jobs_tenant_id_key_id_api_keys"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "input_file_id"],
            ["files.tenant_id", "files.id"],
            ondelete="RESTRICT",
            name=op.f("fk_jobs_tenant_id_input_file_id_files"),
        ),
        sa.CheckConstraint("type IN ('transcription', 'conversion', 'edit')", name=op.f("ck_jobs_type")),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')", name=op.f("ck_jobs_status")
        ),
        sa.CheckConstraint("priority BETWEEN 0 AND 9", name=op.f("ck_jobs_priority")),
        sa.CheckConstraint(
            "(status = 'running') = (claimed_by IS NOT NULL)", name=op.f("ck_jobs_claimed_while_running")
        ),
        sa.CheckConstraint(
            "(status = 'running') = (lease_expires_at IS NOT NULL)", name=op.f("ck_jobs_lease_while_running")
        ),
        sa.CheckConstraint(
            "(status IN ('succeeded', 'failed', 'cancelled')) = (finished_at IS NOT NULL)",
            name=op.f("ck_jobs_finished_at"),
        ),
        sa.CheckConstraint(
            "attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts", name=op.f("ck_jobs_attempts")
        ),
        sa.CheckConstraint("client_ref IS NULL OR length(client_ref) <= 200", name=op.f("ck_jobs_client_ref_length")),
        sa.CheckConstraint("length(pool) BETWEEN 1 AND 40", name=op.f("ck_jobs_pool_length")),
        sa.CheckConstraint("handbacks >= 0 AND lease_losses >= 0 AND handovers >= 0", name=op.f("ck_jobs_counters")),
        _pk("jobs"),
        _tenant_fk("jobs"),
    )
    # Free space on each page for HOT updates of lease, stage and progress (no index
    # on those columns, see store/tables.py).
    # Autovacuum after 2 % (at least 1000 rows) changed: the queue's rows churn. Pool
    # names are plain identifiers (the notification channel speech_jobs_<pool>).
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "ALTER TABLE jobs SET (fillfactor = 85, autovacuum_vacuum_scale_factor = 0.02, "
            "autovacuum_vacuum_threshold = 1000)"
        )
        op.execute("ALTER TABLE jobs ADD CONSTRAINT ck_jobs_pool_name CHECK (pool ~ '^[a-z][a-z0-9_]{0,39}$')")
    op.create_index(
        op.f("ix_jobs_claim"),
        "jobs",
        ["pool", sa.text("priority DESC"), "run_after", "id"],
        postgresql_where=sa.text("status = 'queued'"),
        sqlite_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        op.f("ix_jobs_running"),
        "jobs",
        ["tenant_id"],
        postgresql_where=sa.text("status = 'running'"),
        sqlite_where=sa.text("status = 'running'"),
    )
    op.create_index(
        op.f("ix_jobs_tenant_id_input_file_id"),
        "jobs",
        ["tenant_id", "input_file_id"],
        postgresql_where=sa.text("input_file_id IS NOT NULL"),
        sqlite_where=sa.text("input_file_id IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_jobs_tenant_id_client_ref_id"),
        "jobs",
        ["tenant_id", "client_ref", "id"],
        postgresql_where=sa.text("client_ref IS NOT NULL"),
        sqlite_where=sa.text("client_ref IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_jobs_tenant_id_id_open"),
        "jobs",
        ["tenant_id", "id"],
        postgresql_where=sa.text("status IN ('queued', 'running')"),
        sqlite_where=sa.text("status IN ('queued', 'running')"),
    )


def _upgrade_job_children() -> None:
    op.create_table(
        "job_events",
        sa.Column("id", BIGINT, sa.Identity(), nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("job_id", UUID, nullable=False),
        _now_column("at"),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("data", JSON, nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_id"],
            ["jobs.tenant_id", "jobs.id"],
            ondelete="CASCADE",
            name=op.f("fk_job_events_tenant_id_job_id_jobs"),
        ),
        sa.CheckConstraint("length(kind) BETWEEN 1 AND 64", name=op.f("ck_job_events_kind_length")),
        _pk("job_events"),
    )
    op.create_index(op.f("ix_job_events_tenant_id_job_id_id"), "job_events", ["tenant_id", "job_id", "id"])
    op.create_table(
        "transcripts",
        sa.Column("id", UUID, nullable=False),
        _tenant_id(),
        sa.Column("job_id", UUID, nullable=False),
        sa.Column("blob_key", sa.Text, nullable=False),
        sa.Column("bytes", BIGINT, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("json_bytes", BIGINT, nullable=False),
        sa.Column("format_version", sa.SmallInteger, nullable=False),
        sa.Column("languages", JSON, nullable=True),
        sa.Column("duration_ms", BIGINT, nullable=True),
        sa.Column("segment_count", sa.Integer, nullable=True),
        sa.Column("complete", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("expires_at", TIMESTAMP, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_transcripts_tenant_id_id")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_id"],
            ["jobs.tenant_id", "jobs.id"],
            ondelete="CASCADE",
            name=op.f("fk_transcripts_tenant_id_job_id_jobs"),
        ),
        _pk("transcripts"),
        _tenant_fk("transcripts"),
    )
    op.create_index(op.f("ix_transcripts_tenant_id_job_id"), "transcripts", ["tenant_id", "job_id"])


def _upgrade_operations() -> None:
    op.create_table(
        "workers",
        sa.Column("id", UUID, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("pool", sa.Text, nullable=True),
        sa.Column("host", sa.Text, nullable=False),
        sa.Column("version", sa.Text, nullable=False),
        sa.Column("devices", JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("models", JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("installed", JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("current_job_id", UUID, nullable=True),
        _now_column("started_at"),
        _now_column("heartbeat_at"),
        sa.CheckConstraint(
            "kind IN ('inference', 'media', 'housekeeper', 'realtime', 'local')", name=op.f("ck_workers_kind")
        ),
        sa.CheckConstraint(
            "state IN ('starting', 'loading', 'idle', 'busy', 'draining', 'stopped', 'error')",
            name=op.f("ck_workers_state"),
        ),
        _pk("workers"),
    )
    op.create_table(
        "usage_records",
        sa.Column("id", BIGINT, sa.Identity(), nullable=False),
        _tenant_id(),
        sa.Column("key_id", UUID, nullable=True),
        sa.Column("job_id", UUID, nullable=True),
        _now_column("at"),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("model_id", sa.Text, nullable=True),
        sa.Column("location", sa.Text, nullable=False, server_default=sa.text("'local'")),
        sa.Column("vendor", sa.Text, nullable=True),
        sa.Column("audio_ms", BIGINT, nullable=False, server_default=sa.text("0")),
        sa.Column("compute_ms", BIGINT, nullable=False, server_default=sa.text("0")),
        sa.Column("device", sa.Text, nullable=True),
        sa.Column("bytes_in", BIGINT, nullable=True),
        sa.Column("bytes_out", BIGINT, nullable=True),
        sa.Column("cost_micros", BIGINT, nullable=True),
        sa.Column("currency", sa.Text, nullable=True),
        sa.Column("cost_estimated", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.CheckConstraint("location IN ('local', 'remote')", name=op.f("ck_usage_records_location")),
        sa.CheckConstraint("currency IS NULL OR length(currency) = 3", name=op.f("ck_usage_records_currency")),
        _pk("usage_records"),
        _tenant_fk("usage_records"),
    )
    op.create_index(op.f("ix_usage_records_tenant_id_at"), "usage_records", ["tenant_id", "at"])
    op.create_table(
        "outbox_events",
        sa.Column("id", UUID, nullable=False),
        _tenant_id(),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("subject_id", UUID, nullable=True),
        sa.Column("payload", JSON, nullable=False),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("dispatched_at", TIMESTAMP, nullable=True),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_outbox_events_tenant_id_id")),
        _pk("outbox_events"),
        _tenant_fk("outbox_events"),
    )
    op.create_index(
        op.f("ix_outbox_events_undispatched"),
        "outbox_events",
        ["id"],
        postgresql_where=sa.text("dispatched_at IS NULL"),
        sqlite_where=sa.text("dispatched_at IS NULL"),
    )


def _upgrade_idempotency() -> None:
    op.create_table(
        "idempotency_keys",
        _tenant_id(),
        sa.Column("operation", sa.Text, nullable=False),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("request_hash", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("lock_token", UUID, nullable=True),
        sa.Column("locked_until", TIMESTAMP, nullable=True),
        sa.Column("resource_type", sa.Text, nullable=True),
        sa.Column("resource_id", UUID, nullable=True),
        sa.Column("response_status", sa.SmallInteger, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("expires_at", TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "operation", "key", name=op.f("pk_idempotency_keys")),
        sa.CheckConstraint("state IN ('in_progress', 'completed')", name=op.f("ck_idempotency_keys_state")),
        sa.CheckConstraint("length(operation) BETWEEN 1 AND 64", name=op.f("ck_idempotency_keys_operation_length")),
        sa.CheckConstraint("length(key) BETWEEN 1 AND 200", name=op.f("ck_idempotency_keys_key_length")),
        sa.CheckConstraint(
            "state <> 'in_progress' OR (lock_token IS NOT NULL AND locked_until IS NOT NULL)",
            name=op.f("ck_idempotency_keys_lock_while_in_progress"),
        ),
        sa.CheckConstraint(
            "state <> 'completed' OR (resource_id IS NOT NULL AND resource_type IS NOT NULL "
            "AND response_status IS NOT NULL)",
            name=op.f("ck_idempotency_keys_resource_when_completed"),
        ),
        _tenant_fk("idempotency_keys"),
    )
    op.create_index(op.f("ix_idempotency_keys_expires_at"), "idempotency_keys", ["expires_at"])


def upgrade() -> None:
    _upgrade_tenants_and_keys()
    _upgrade_files()
    _upgrade_jobs()
    _upgrade_job_children()
    _upgrade_operations()
    _upgrade_idempotency()


def downgrade() -> None:
    for table in (
        "idempotency_keys",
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
