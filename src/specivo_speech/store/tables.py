"""The database schema as SQLAlchemy Core tables: the one source of truth.

The Alembic revisions (``store/alembic/versions/``) create exactly these tables; a test
compares the catalogue of both and fails on any difference. Since 0.1.0 was published,
an applied revision is never edited: a schema change edits this module and adds a new
revision (``0002_webhooks`` added the webhook tables, ``0004_retention`` the expiry
columns, ``0005_quotas`` the jobs' audio length).

Rules:

- **Ids.** UUID version 7 for everything a client can name, made by
  ``core.ids.new_id()`` and always passed by the application (no database default).
  Append-only internal tables (``job_events``, ``usage_records``) use a bigint identity.
- **Tenants.** Every table that holds tenant data has ``tenant_id`` (not null) as its
  first column, is marked ``info={"tenant_scoped": True}`` (read by the statement guard
  in ``store.guard``) and has ``UNIQUE (tenant_id, id)``. That index serves "newest
  first" listing and is the target of composite foreign keys ``(tenant_id, x_id) ->
  parent (tenant_id, id)``, so the database refuses a reference across tenants.
  Foreign keys to ``tenants`` are ``ON DELETE RESTRICT``: tenant rows are never deleted,
  a purged tenant stays as a scrubbed ``deleted`` row.
- **Enumerations** are ``text`` with a named ``CHECK``, never PostgreSQL enum types.
- **Time.** ``UTCDateTime`` columns; columns that SQL compares against "now" default to
  ``utcnow()`` (the database's clock). The exception is ``created_at``, which has no
  default: a row with a UUID v7 id gets the id's time (``repos._rows.identity``), so it
  is the instant the list filters compare. The id is made when the work starts (a
  file's before its upload or conversion), so ``created_at`` is that moment, not the
  insert. ``idempotency_keys`` (no such id) sets ``utcnow()``.
- **Never index lease or heartbeat columns** (``jobs.lease_expires_at``,
  ``workers.heartbeat_at``), nor other columns rewritten on every heartbeat or progress
  update (``updated_at``, ``progress``). Those updates must stay HOT (heap-only, no
  index writes); ``jobs`` keeps free space on each page for them (fillfactor 85). The
  lease sweep reads the small partial index ``ix_jobs_running`` and filters.
- Constraint and index names follow ``NAMING_CONVENTION``; long ones are named by hand.
"""

from __future__ import annotations

from sqlalchemy import (
    DDL,
    REAL,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    SmallInteger,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    text,
)

from specivo_speech.store.types import BigInt, JSONType, UTCDateTime, utcnow

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=NAMING_CONVENTION)

TENANT = {"tenant_scoped": True}

JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
FINISHED_STATUSES = ("succeeded", "failed", "cancelled")


def _in(column: str, values: tuple[str, ...]) -> str:
    listed = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({listed})"


def _uuid(name: str, *, nullable: bool = True, primary_key: bool = False) -> Column:
    return Column(name, Uuid(as_uuid=True), nullable=nullable and not primary_key, primary_key=primary_key)


def _created_at() -> Column:
    # No default: the repositories set it (the id's time; see the "Time" rule above), so
    # an insert that forgets it fails instead of taking the database clock.
    return Column("created_at", UTCDateTime(), nullable=False)


def _updated_at() -> Column:
    return Column("updated_at", UTCDateTime(), nullable=False, server_default=utcnow())


def _tenant_fk() -> Column:
    return Column("tenant_id", Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False)


tenants = Table(
    "tenants",
    metadata,
    _uuid("id", primary_key=True),
    Column("name", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'active'")),
    Column("policy", JSONType, nullable=False, server_default=text("'{}'")),
    Column("quotas", JSONType, nullable=False, server_default=text("'{}'")),
    Column("retention", JSONType, nullable=False, server_default=text("'{}'")),
    Column("default_language", Text, nullable=True),
    _created_at(),
    _updated_at(),
    # A purged tenant is checked for rows of requests that were in flight until a check
    # ran long enough after the purge (added in 0.2.0, ``housekeeper.purge``).
    Column("purge_settled", Boolean, nullable=False, server_default=text("false")),
    CheckConstraint("length(name) BETWEEN 1 AND 100", name="name_length"),
    CheckConstraint(_in("status", ("active", "suspended", "deleting", "deleted")), name="status"),
    Index(
        "uq_tenants_name",
        "name",
        unique=True,
        postgresql_where=text("status <> 'deleted'"),
        sqlite_where=text("status <> 'deleted'"),
    ),
    # Not tenant data, but a tenant-scoped function may read only its own row: the
    # guard treats ``id`` as this table's tenant column.
    info={"tenant_key": "id"},
)

api_keys = Table(
    "api_keys",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    Column("name", Text, nullable=False),
    Column("prefix", Text, nullable=False),
    Column("key_hash", Text, nullable=False),
    Column("scopes", JSONType, nullable=False),
    Column("local_only", Boolean, nullable=False, server_default=text("false")),
    Column("allowed_cidrs", JSONType, nullable=True),
    Column("rate_limits", JSONType, nullable=True),
    Column("expires_at", UTCDateTime(), nullable=True),
    _created_at(),
    Column("last_used_at", UTCDateTime(), nullable=True),
    Column("revoked_at", UTCDateTime(), nullable=True),
    UniqueConstraint("key_hash"),
    UniqueConstraint("prefix"),
    UniqueConstraint("tenant_id", "id"),
    UniqueConstraint("tenant_id", "name"),
    CheckConstraint("length(key_hash) = 64", name="key_hash_length"),
    CheckConstraint("length(name) BETWEEN 1 AND 100", name="name_length"),
    info=TENANT,
)

files = Table(
    "files",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("role", Text, nullable=False, server_default=text("'source'")),
    Column("blob_key", Text, nullable=True),
    Column("bytes", BigInt, nullable=True),
    Column("sha256", Text, nullable=True),
    Column("media", JSONType, nullable=True),
    _uuid("derived_from_id"),
    Column("filename", Text, nullable=True),
    Column("client_ref", Text, nullable=True),
    Column("metadata", JSONType, nullable=True),
    Column("expires_at", UTCDateTime(), nullable=True),
    Column("deleted_at", UTCDateTime(), nullable=True),
    _created_at(),
    _updated_at(),
    # An upload kept this long after its last job ended (added in 0.2.0): the expiry
    # sweep moves expires_at on while jobs read it. Null: expires_at is fixed; 0 with a
    # null expires_at: an upload or output kept until deleted by its period (null with a
    # null expires_at: stored before 0.2.0, for ``retention backfill``).
    Column("keep_after_use_secs", BigInt, nullable=True),
    # The ``expires_at`` a ``file.expiring`` event was written for (added in 0.3.0): an
    # expiry moved later gets a new notice.
    Column("expiry_notice_for", UTCDateTime(), nullable=True),
    UniqueConstraint("tenant_id", "id"),
    ForeignKeyConstraint(
        ["tenant_id", "derived_from_id"],
        ["files.tenant_id", "files.id"],
        ondelete="RESTRICT",
        name="fk_files_tenant_id_derived_from_id_files",
    ),
    CheckConstraint(_in("status", ("pending", "ready", "failed", "deleted")), name="status"),
    CheckConstraint(_in("role", ("source", "recognition", "converted", "edited")), name="role"),
    CheckConstraint("status <> 'ready' OR blob_key IS NOT NULL", name="ready_has_blob"),
    CheckConstraint("(status = 'deleted') = (deleted_at IS NOT NULL)", name="deleted_at"),
    CheckConstraint("client_ref IS NULL OR length(client_ref) <= 200", name="client_ref_length"),
    Index(
        "ix_files_tenant_id_derived_from_id",
        "tenant_id",
        "derived_from_id",
        postgresql_where=text("derived_from_id IS NOT NULL"),
        sqlite_where=text("derived_from_id IS NOT NULL"),
    ),
    # One live recognition copy per file: two jobs preparing the same file at once
    # cannot both store one.
    Index(
        "uq_files_recognition_copy",
        "tenant_id",
        "derived_from_id",
        unique=True,
        postgresql_where=text("role = 'recognition' AND status <> 'deleted'"),
        sqlite_where=text("role = 'recognition' AND status <> 'deleted'"),
    ),
    # The expiry sweep (added in 0.2.0): live files by expiry.
    Index(
        "ix_files_expires_at",
        "expires_at",
        postgresql_where=text("status <> 'deleted' AND expires_at IS NOT NULL"),
        sqlite_where=text("status <> 'deleted' AND expires_at IS NOT NULL"),
    ),
    # The tombstone sweep (added in 0.2.0): deleted files by when.
    Index(
        "ix_files_deleted_at",
        "deleted_at",
        postgresql_where=text("status = 'deleted'"),
        sqlite_where=text("status = 'deleted'"),
    ),
    # The list filter ?client_ref=, newest first.
    Index(
        "ix_files_tenant_id_client_ref_id",
        "tenant_id",
        "client_ref",
        "id",
        postgresql_where=text("client_ref IS NOT NULL"),
        sqlite_where=text("client_ref IS NOT NULL"),
    ),
    info=TENANT,
)

jobs = Table(
    "jobs",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    _uuid("key_id"),
    Column("type", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'queued'")),
    Column("stage", Text, nullable=True),
    # The worker pool that runs the job (inference, media, ...); workers claim only
    # their configured pools.
    Column("pool", Text, nullable=False, server_default=text("'media'")),
    Column("priority", SmallInteger, nullable=False, server_default=text("5")),
    Column("request", JSONType, nullable=False),
    Column("plan", JSONType, nullable=True),
    Column("stages", JSONType, nullable=True),
    Column("primary_model_id", Text, nullable=True),
    _uuid("input_file_id"),
    Column("progress", REAL, nullable=True),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("max_attempts", Integer, nullable=False, server_default=text("3")),
    Column("run_after", UTCDateTime(), nullable=False, server_default=utcnow()),
    # The worker that holds the job. No foreign key: an operational pointer, compared
    # by the conditional updates of the claim, the heartbeat and the finish.
    _uuid("claimed_by"),
    Column("lease_expires_at", UTCDateTime(), nullable=True),
    Column("handbacks", Integer, nullable=False, server_default=text("0")),
    Column("lease_losses", Integer, nullable=False, server_default=text("0")),
    # Moves to another pool (prepare in media, then recognition in inference, ...).
    Column("handovers", Integer, nullable=False, server_default=text("0")),
    Column("cancel_requested", Boolean, nullable=False, server_default=text("false")),
    Column("result", JSONType, nullable=True),
    Column("error", JSONType, nullable=True),
    Column("warnings", JSONType, nullable=True),
    Column("client_ref", Text, nullable=True),
    Column("metadata", JSONType, nullable=True),
    _created_at(),
    _updated_at(),
    Column("started_at", UTCDateTime(), nullable=True),
    Column("finished_at", UTCDateTime(), nullable=True),
    # The record is kept this long after the job ended (added in 0.2.0; null: until
    # deleted); expires_at is set with finished_at and cleared by a retry.
    Column("retain_secs", BigInt, nullable=True),
    Column("expires_at", UTCDateTime(), nullable=True),
    # The job's audio in milliseconds, for the admission control and the quotas (added in
    # 0.3.0): at submit the input's probed duration, or its size at ADMISSION_AUDIO_KBPS
    # (an estimate); the probe of the prepare stage replaces it. Null: not known
    # (jobs queued before 0.3.0 count 0).
    Column("audio_ms", BigInt, nullable=True),
    # The W3C traceparent the job's spans continue (added in 0.3.0; core.tracing). Null: none.
    Column("trace_parent", Text, nullable=True),
    # The webhook endpoint the job's events go to (added in 0.3.0); null: the tenant's
    # default endpoint, else every subscribed one. No foreign key: a deleted endpoint
    # leaves the id, and the job's events then go nowhere. Never queried: no index.
    _uuid("webhook_endpoint_id"),
    UniqueConstraint("tenant_id", "id"),
    # Purge deletes a tenant's jobs before its keys: NO ACTION, no index on key_id.
    ForeignKeyConstraint(
        ["tenant_id", "key_id"],
        ["api_keys.tenant_id", "api_keys.id"],
        name="fk_jobs_tenant_id_key_id_api_keys",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "input_file_id"],
        ["files.tenant_id", "files.id"],
        ondelete="RESTRICT",
        name="fk_jobs_tenant_id_input_file_id_files",
    ),
    CheckConstraint(_in("type", ("transcription", "conversion", "edit")), name="type"),
    CheckConstraint(_in("status", JOB_STATUSES), name="status"),
    CheckConstraint("priority BETWEEN 0 AND 9", name="priority"),
    CheckConstraint("(status = 'running') = (claimed_by IS NOT NULL)", name="claimed_while_running"),
    CheckConstraint("(status = 'running') = (lease_expires_at IS NOT NULL)", name="lease_while_running"),
    CheckConstraint(f"({_in('status', FINISHED_STATUSES)}) = (finished_at IS NOT NULL)", name="finished_at"),
    CheckConstraint("attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts", name="attempts"),
    CheckConstraint("client_ref IS NULL OR length(client_ref) <= 200", name="client_ref_length"),
    CheckConstraint("length(pool) BETWEEN 1 AND 40", name="pool_length"),
    CheckConstraint("handbacks >= 0 AND lease_losses >= 0 AND handovers >= 0", name="counters"),
    # Only an ended job has an expiry (added in 0.2.0): a new way to end a job that
    # forgets ``finished_at`` fails here instead of keeping an expiry on an open job.
    CheckConstraint("expires_at IS NULL OR finished_at IS NOT NULL", name="expires_at"),
    # Running jobs per tenant (the claim's per-tenant limit) and the lease sweep.
    Index(
        "ix_jobs_running",
        "tenant_id",
        postgresql_where=text("status = 'running'"),
        sqlite_where=text("status = 'running'"),
    ),
    # Foreign key check when a file is deleted; "file in use".
    Index(
        "ix_jobs_tenant_id_input_file_id",
        "tenant_id",
        "input_file_id",
        postgresql_where=text("input_file_id IS NOT NULL"),
        sqlite_where=text("input_file_id IS NOT NULL"),
    ),
    # The list filter ?client_ref=, newest first.
    Index(
        "ix_jobs_tenant_id_client_ref_id",
        "tenant_id",
        "client_ref",
        "id",
        postgresql_where=text("client_ref IS NOT NULL"),
        sqlite_where=text("client_ref IS NOT NULL"),
    ),
    # The expiry sweep (added in 0.2.0): ended jobs by expiry. Set once, when the job
    # ends (never on a heartbeat).
    Index(
        "ix_jobs_expires_at",
        "expires_at",
        postgresql_where=text("expires_at IS NOT NULL"),
        sqlite_where=text("expires_at IS NOT NULL"),
    ),
    # A tenant's open jobs (?status=queued|running), newest first. Small: open jobs only.
    Index(
        "ix_jobs_tenant_id_id_open",
        "tenant_id",
        "id",
        postgresql_where=text("status IN ('queued', 'running')"),
        sqlite_where=text("status IN ('queued', 'running')"),
    ),
    info=TENANT,
)

# Free space on each page for HOT updates of the lease, stage and progress columns, and
# autovacuum after 2 % (at least 1000 rows) changed instead of 20 %: the queue's rows
# churn, and dead entries in ix_jobs_claim slow the claim.
JOBS_STORAGE_DDL = (
    "ALTER TABLE jobs SET (fillfactor = 85, autovacuum_vacuum_scale_factor = 0.02, autovacuum_vacuum_threshold = 1000)"
)
# A pool name is a plain identifier: part of the notification channel speech_jobs_<pool>
# (core.settings.POOL_NAME_PATTERN). PostgreSQL only; the length check above is portable.
JOBS_POOL_NAME_DDL = "ALTER TABLE jobs ADD CONSTRAINT ck_jobs_pool_name CHECK (pool ~ '^[a-z][a-z0-9_]{0,39}$')"
event.listen(jobs, "after_create", DDL(JOBS_STORAGE_DDL).execute_if(dialect="postgresql"))
event.listen(jobs, "after_create", DDL(JOBS_POOL_NAME_DDL).execute_if(dialect="postgresql"))

# The claim: WHERE status = 'queued' AND pool IN (:pools) AND run_after <= now()
# ORDER BY priority DESC, id. run_after is a key column so that jobs waiting for a
# retry are skipped inside the index (no heap visit); it costs no HOT update, since
# run_after only changes together with status.
Index(
    "ix_jobs_claim",
    jobs.c.pool,
    jobs.c.priority.desc(),
    jobs.c.run_after,
    jobs.c.id,
    postgresql_where=text("status = 'queued'"),
    sqlite_where=text("status = 'queued'"),
)

job_events = Table(
    "job_events",
    metadata,
    Column("id", BigInt, Identity(), primary_key=True),
    # Must reference an existing job of the same tenant (composite key below), so no
    # foreign key of its own to tenants.
    Column("tenant_id", Uuid(as_uuid=True), nullable=False),
    _uuid("job_id", nullable=False),
    Column("at", UTCDateTime(), nullable=False, server_default=utcnow()),
    Column("kind", Text, nullable=False),
    Column("data", JSONType, nullable=True),
    ForeignKeyConstraint(
        ["tenant_id", "job_id"],
        ["jobs.tenant_id", "jobs.id"],
        ondelete="CASCADE",
        name="fk_job_events_tenant_id_job_id_jobs",
    ),
    CheckConstraint("length(kind) BETWEEN 1 AND 64", name="kind_length"),
    Index("ix_job_events_tenant_id_job_id_id", "tenant_id", "job_id", "id"),
    info=TENANT,
)

transcripts = Table(
    "transcripts",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    _uuid("job_id", nullable=False),
    Column("blob_key", Text, nullable=False),
    Column("bytes", BigInt, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("json_bytes", BigInt, nullable=False),
    Column("format_version", SmallInteger, nullable=False),
    Column("languages", JSONType, nullable=True),
    Column("duration_ms", BigInt, nullable=True),
    Column("segment_count", Integer, nullable=True),
    Column("complete", Boolean, nullable=False, server_default=text("true")),
    Column("expires_at", UTCDateTime(), nullable=True),
    _created_at(),
    # A deleted transcript stays as a tombstone with its job (added in 0.2.0): its
    # content is gone; ``expiry`` (410 transcript_expired) or ``api`` (410
    # transcript_deleted).
    Column("deleted_at", UTCDateTime(), nullable=True),
    Column("deleted_by", Text, nullable=True),
    UniqueConstraint("tenant_id", "id"),
    CheckConstraint("deleted_by IS NULL OR deleted_by IN ('expiry', 'api')", name="deleted_by"),
    CheckConstraint("(deleted_at IS NULL) = (deleted_by IS NULL)", name="deleted_at"),
    ForeignKeyConstraint(
        ["tenant_id", "job_id"],
        ["jobs.tenant_id", "jobs.id"],
        ondelete="CASCADE",
        name="fk_transcripts_tenant_id_job_id_jobs",
    ),
    Index("ix_transcripts_tenant_id_job_id", "tenant_id", "job_id"),
    # The expiry sweep (added in 0.2.0): live transcripts by expiry.
    Index(
        "ix_transcripts_expires_at",
        "expires_at",
        postgresql_where=text("deleted_at IS NULL AND expires_at IS NOT NULL"),
        sqlite_where=text("deleted_at IS NULL AND expires_at IS NOT NULL"),
    ),
    info=TENANT,
)

workers = Table(
    "workers",
    metadata,
    _uuid("id", primary_key=True),
    Column("kind", Text, nullable=False),
    Column("pool", Text, nullable=True),
    Column("host", Text, nullable=False),
    Column("version", Text, nullable=False),
    Column("devices", JSONType, nullable=False, server_default=text("'[]'")),
    # The models loaded now, and the catalogue ids this worker can load (installed in
    # its MODELS_DIR, adapter importable, device listed): GET /v1/capabilities and the
    # planner route only to those.
    Column("models", JSONType, nullable=False, server_default=text("'[]'")),
    Column("installed", JSONType, nullable=False, server_default=text("'[]'")),
    Column("state", Text, nullable=False),
    # No foreign key: an operational pointer, like jobs.claimed_by.
    _uuid("current_job_id"),
    Column("started_at", UTCDateTime(), nullable=False, server_default=utcnow()),
    Column("heartbeat_at", UTCDateTime(), nullable=False, server_default=utcnow()),
    # The audio encoders of the conversion presets that this worker's ffmpeg has, found
    # at its start (``core.conversions.PRESET_ENCODERS``); null: not checked (no media
    # pool, an older release, or the check failed). Added in 0.3.0.
    Column("encoders", JSONType, nullable=True),
    CheckConstraint(_in("kind", ("inference", "media", "housekeeper", "realtime", "local")), name="kind"),
    CheckConstraint(
        _in("state", ("starting", "loading", "idle", "busy", "draining", "stopped", "error")), name="state"
    ),
)

usage_records = Table(
    "usage_records",
    metadata,
    Column("id", BigInt, Identity(), primary_key=True),
    _tenant_fk(),
    # No foreign keys: usage outlives keys and jobs.
    _uuid("key_id"),
    _uuid("job_id"),
    Column("at", UTCDateTime(), nullable=False, server_default=utcnow()),
    Column("kind", Text, nullable=False),
    Column("model_id", Text, nullable=True),
    Column("location", Text, nullable=False, server_default=text("'local'")),
    Column("vendor", Text, nullable=True),
    Column("audio_ms", BigInt, nullable=False, server_default=text("0")),
    Column("compute_ms", BigInt, nullable=False, server_default=text("0")),
    Column("device", Text, nullable=True),
    Column("bytes_in", BigInt, nullable=True),
    Column("bytes_out", BigInt, nullable=True),
    # Millionths of the currency unit: exact sums without a decimal type.
    Column("cost_micros", BigInt, nullable=True),
    Column("currency", Text, nullable=True),
    Column("cost_estimated", Boolean, nullable=False, server_default=text("false")),
    CheckConstraint(_in("location", ("local", "remote")), name="location"),
    CheckConstraint("currency IS NULL OR length(currency) = 3", name="currency"),
    Index("ix_usage_records_tenant_id_at", "tenant_id", "at"),
    info=TENANT,
)

outbox_events = Table(
    "outbox_events",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    Column("type", Text, nullable=False),
    # The job (or other resource) the event is about. No foreign key: the event may
    # outlive it.
    _uuid("subject_id"),
    Column("payload", JSONType, nullable=False),
    _created_at(),
    Column("dispatched_at", UTCDateTime(), nullable=True),
    # The webhook endpoint the event goes to, when its writer knows it (added in 0.3.0:
    # ``job.deleted``, whose job is gone at fan-out). No foreign key.
    _uuid("endpoint_id"),
    UniqueConstraint("tenant_id", "id"),
    Index(
        "ix_outbox_events_undispatched",
        "id",
        postgresql_where=text("dispatched_at IS NULL"),
        sqlite_where=text("dispatched_at IS NULL"),
    ),
    info=TENANT,
)

webhook_endpoints = Table(
    "webhook_endpoints",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    Column("url", Text, nullable=False),
    Column("description", Text, nullable=True),
    # The event types it receives: a JSON list of strings.
    Column("events", JSONType, nullable=False),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    # Why it is off: ``api`` (a client turned it off) or ``failing`` (only failures for
    # WEBHOOK_DISABLE_AFTER_DAYS).
    Column("disabled_reason", Text, nullable=True),
    # The signing secret, sealed with SPEECH_SECRET_KEY (core.secrets); never in clear.
    Column("secret", Text, nullable=False),
    # After a rotation the old secret signs too, until previous_secret_expires_at.
    Column("previous_secret", Text, nullable=True),
    Column("previous_secret_expires_at", UTCDateTime(), nullable=True),
    # The first failure of an unbroken run of failures; cleared by a success.
    Column("failing_since", UTCDateTime(), nullable=True),
    _created_at(),
    _updated_at(),
    # The tenant's default endpoint (added in 0.3.0): the events of jobs that name no
    # endpoint, and of files, go to it alone. At most one per tenant.
    Column("is_default", Boolean, nullable=False, server_default=text("false")),
    UniqueConstraint("tenant_id", "id"),
    CheckConstraint("length(url) BETWEEN 1 AND 2048", name="url_length"),
    CheckConstraint("description IS NULL OR length(description) <= 200", name="description_length"),
    CheckConstraint("disabled_reason IS NULL OR disabled_reason IN ('api', 'failing')", name="disabled_reason"),
    CheckConstraint("enabled = (disabled_reason IS NULL)", name="enabled_reason"),
    CheckConstraint("(previous_secret IS NULL) = (previous_secret_expires_at IS NULL)", name="previous_secret"),
    Index(
        "uq_webhook_endpoints_default",
        "tenant_id",
        unique=True,
        postgresql_where=text("is_default"),
        sqlite_where=text("is_default"),
    ),
    info=TENANT,
)

DELIVERY_STATUSES = ("pending", "succeeded", "failed")

webhook_deliveries = Table(
    "webhook_deliveries",
    metadata,
    _uuid("id", primary_key=True),
    # Must belong to an endpoint of the same tenant (composite key below).
    Column("tenant_id", Uuid(as_uuid=True), nullable=False),
    _uuid("endpoint_id", nullable=False),
    # The event (the outbox row's id, or a new one for a ping): the webhook-id header,
    # the same on every attempt and on a redelivery.
    _uuid("event_id", nullable=False),
    Column("event_type", Text, nullable=False),
    # The job the event is about. No foreign key: the delivery may outlive it.
    _uuid("subject_id"),
    # The exact request body, rendered once at fan-out: every attempt signs the same bytes.
    Column("body", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    # When the next attempt is due; while an attempt runs, when its lease runs out.
    Column("next_attempt_at", UTCDateTime(), nullable=False, server_default=utcnow()),
    # The housekeeper running an attempt now. No index (see the module rules).
    _uuid("lease_token"),
    Column("lease_expires_at", UTCDateTime(), nullable=True),
    Column("last_attempt_at", UTCDateTime(), nullable=True),
    Column("last_status_code", SmallInteger, nullable=True),
    Column("last_error", Text, nullable=True),
    Column("last_response", Text, nullable=True),
    Column("delivered_at", UTCDateTime(), nullable=True),
    # The delivery this one sends again (POST /v1/webhook-deliveries/{id}/redeliver).
    _uuid("redelivery_of"),
    _created_at(),
    _updated_at(),
    UniqueConstraint("tenant_id", "id"),
    ForeignKeyConstraint(
        ["tenant_id", "endpoint_id"],
        ["webhook_endpoints.tenant_id", "webhook_endpoints.id"],
        ondelete="CASCADE",
        name="fk_webhook_deliveries_tenant_id_endpoint_id_webhook_endpoints",
    ),
    CheckConstraint(_in("status", DELIVERY_STATUSES), name="status"),
    CheckConstraint("attempts >= 0", name="attempts"),
    CheckConstraint("(status = 'succeeded') = (delivered_at IS NOT NULL)", name="delivered_at"),
    CheckConstraint("(lease_token IS NULL) = (lease_expires_at IS NULL)", name="lease"),
    CheckConstraint("last_response IS NULL OR length(last_response) <= 200", name="last_response_length"),
    CheckConstraint("length(event_type) BETWEEN 1 AND 64", name="event_type_length"),
    # The claim: pending deliveries by due time.
    Index(
        "ix_webhook_deliveries_due",
        "next_attempt_at",
        postgresql_where=text("status = 'pending'"),
        sqlite_where=text("status = 'pending'"),
    ),
    # An endpoint's deliveries, newest first (the list filter, the cascade, the
    # in-flight count of the claim).
    Index("ix_webhook_deliveries_tenant_id_endpoint_id_id", "tenant_id", "endpoint_id", "id"),
    # The list filter ?job_id=, newest first.
    Index(
        "ix_webhook_deliveries_tenant_id_subject_id_id",
        "tenant_id",
        "subject_id",
        "id",
        postgresql_where=text("subject_id IS NOT NULL"),
        sqlite_where=text("subject_id IS NOT NULL"),
    ),
    # One first delivery of an event per endpoint: a repeated fan-out cannot double it.
    Index(
        "uq_webhook_deliveries_event",
        "tenant_id",
        "endpoint_id",
        "event_id",
        unique=True,
        postgresql_where=text("redelivery_of IS NULL"),
        sqlite_where=text("redelivery_of IS NULL"),
    ),
    info=TENANT,
)

FETCH_STATUSES = ("pending", "succeeded", "failed")

# Fetch by URL (added in 0.4.0): one row per file created from a URL, the housekeeper's
# work item. The row lives as long as its file (deleted with it).
url_fetches = Table(
    "url_fetches",
    metadata,
    # The file's id: one fetch per file.
    _uuid("id", primary_key=True),
    Column("tenant_id", Uuid(as_uuid=True), nullable=False),
    # The URL sealed with SPEECH_SECRET_KEY (``core.secrets``, bound to tenant and file): its
    # query often holds a signature. Cleared when the fetch ends either way.
    Column("sealed_url", Text, nullable=True),
    # The URL's host only, for the operator's logs and the file resource.
    Column("host", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    # When the next attempt is due; while one runs, when its lease runs out.
    Column("next_attempt_at", UTCDateTime(), nullable=False, server_default=utcnow()),
    # The housekeeper running an attempt now. No index (see the module rules).
    _uuid("lease_token"),
    Column("lease_expires_at", UTCDateTime(), nullable=True),
    Column("last_error", Text, nullable=True),
    Column("last_status_code", SmallInteger, nullable=True),
    Column("finished_at", UTCDateTime(), nullable=True),
    _created_at(),
    _updated_at(),
    UniqueConstraint("tenant_id", "id"),
    ForeignKeyConstraint(
        ["tenant_id", "id"],
        ["files.tenant_id", "files.id"],
        ondelete="CASCADE",
        name="fk_url_fetches_tenant_id_id_files",
    ),
    CheckConstraint(_in("status", FETCH_STATUSES), name="status"),
    CheckConstraint("attempts >= 0", name="attempts"),
    CheckConstraint("(status = 'pending') = (finished_at IS NULL)", name="finished_at"),
    CheckConstraint("status = 'pending' OR sealed_url IS NULL", name="sealed_url_cleared"),
    CheckConstraint("(lease_token IS NULL) = (lease_expires_at IS NULL)", name="lease"),
    CheckConstraint("length(host) BETWEEN 1 AND 255", name="host_length"),
    CheckConstraint("last_error IS NULL OR length(last_error) <= 64", name="last_error_length"),
    # The claim: pending fetches by due time.
    Index(
        "ix_url_fetches_due",
        "next_attempt_at",
        postgresql_where=text("status = 'pending'"),
        sqlite_where=text("status = 'pending'"),
    ),
    info=TENANT,
)

idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    _tenant_fk(),
    # A stable operation name (files.create, transcriptions.create), not a path.
    Column("operation", Text, nullable=False),
    Column("key", Text, nullable=False),
    # Hex SHA-256 of the request's fingerprint.
    Column("request_hash", Text, nullable=False),
    Column("state", Text, nullable=False),
    # The request holding the key while in progress: takeover, completion and release
    # are conditional on it.
    _uuid("lock_token"),
    Column("locked_until", UTCDateTime(), nullable=True),
    # What the first request created; a replay renders the resource as it is now.
    Column("resource_type", Text, nullable=True),
    _uuid("resource_id"),
    Column("response_status", SmallInteger, nullable=True),
    _created_at(),
    Column("expires_at", UTCDateTime(), nullable=False),
    PrimaryKeyConstraint("tenant_id", "operation", "key"),
    CheckConstraint(_in("state", ("in_progress", "completed")), name="state"),
    CheckConstraint("length(operation) BETWEEN 1 AND 64", name="operation_length"),
    CheckConstraint("length(key) BETWEEN 1 AND 200", name="key_length"),
    CheckConstraint(
        "state <> 'in_progress' OR (lock_token IS NOT NULL AND locked_until IS NOT NULL)",
        name="lock_while_in_progress",
    ),
    CheckConstraint(
        "state <> 'completed' OR (resource_id IS NOT NULL AND resource_type IS NOT NULL "
        "AND response_status IS NOT NULL)",
        name="resource_when_completed",
    ),
    # The expiry sweep.
    Index("ix_idempotency_keys_expires_at", "expires_at"),
    info=TENANT,
)

# ``expiry`` (the housekeeper's sweeps) and ``purge`` (a tenant purge) added with 0004.
DELETION_CAUSES = ("api", "delete_source", "retention", "job_delete", "expiry", "purge")

# What a deletion removed, kept after the content is gone (added in 0.2.0). Ids and
# counts only, never a name or a checksum.
deletion_receipts = Table(
    "deletion_receipts",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    Column("cause", Text, nullable=False),
    # No foreign keys: a receipt outlives the key and the job.
    _uuid("key_id"),
    _uuid("job_id"),
    # The files marked deleted: the one asked for first, then what went with it.
    Column("file_ids", JSONType, nullable=False),
    Column("blobs", Integer, nullable=False, server_default=text("0")),
    Column("blobs_removed", Integer, nullable=False, server_default=text("0")),
    _created_at(),
    Column("completed_at", UTCDateTime(), nullable=True),
    # Added with 0004: transcripts and job records deleted, and a purge's counts.
    Column("transcript_ids", JSONType, nullable=False, server_default=text("'[]'")),
    Column("job_ids", JSONType, nullable=False, server_default=text("'[]'")),
    Column("counts", JSONType, nullable=True),
    UniqueConstraint("tenant_id", "id"),
    CheckConstraint(_in("cause", DELETION_CAUSES), name="cause"),
    CheckConstraint("blobs >= 0 AND blobs_removed >= 0 AND blobs_removed <= blobs", name="blobs"),
    info=TENANT,
)

# The audit log (added in 0.3.0): who changed what, append-only for every process. Not
# a tenant table: ``tenant_id`` is the tenant acted on (null: deployment-wide), and the
# rows outlive the tenant (a purge leaves them). No foreign keys, so nothing cascades
# into it. Ids, counts and setting names only: never text, names, URLs or metadata.
# ``id`` and ``at`` come from the database and ``db_role`` is the connected role
# (``current_user``): the service roles may insert every other column only, so they
# cannot backdate a row or claim another role's rows (``store.roles``). Rows are deleted
# only by ``audit_log_expire()`` (``0007_audit_log``), after ``audit_settings``.
AUDIT_ACTOR_KINDS = ("key", "cli", "system")

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", BigInt, Identity(always=True), primary_key=True),
    Column("at", UTCDateTime(), nullable=False, server_default=utcnow()),
    Column("db_role", Text, nullable=False, server_default=text("CURRENT_USER")),
    _uuid("tenant_id"),
    Column("actor_kind", Text, nullable=False),
    # The key that acted (``api_keys.id``; kind ``key``).
    _uuid("actor_key_id"),
    Column("action", Text, nullable=False),
    Column("target_kind", Text, nullable=True),
    Column("target_id", Text, nullable=True),
    # The client address as the API saw it (after trusted proxy headers).
    Column("ip", Text, nullable=True),
    # The request id: the client's ``X-Request-ID`` when it sent a valid one.
    Column("request_id", Text, nullable=True),
    Column("details", JSONType, nullable=False, server_default=text("'{}'")),
    CheckConstraint(_in("actor_kind", AUDIT_ACTOR_KINDS), name="actor_kind"),
    # Actions grow: named in code (``store.repos.audit.Action``); here only their shape.
    CheckConstraint("action ~ '^[a-z][a-z_]*\\.[a-z][a-z_]*$'", name="action_format"),
    CheckConstraint(
        "length(coalesce(target_kind, '')) <= 40 AND length(coalesce(target_id, '')) <= 100 "
        "AND length(coalesce(ip, '')) <= 64 AND length(coalesce(request_id, '')) <= 128",
        name="lengths",
    ),
    Index("ix_audit_log_at", "at"),
    Index("ix_audit_log_tenant_id_id", "tenant_id", "id"),
)

# The audit log's own policy, one row, written only by the schema owner
# (``specivo-speech audit retention``): rows older than ``retention_days`` (0: keep
# them all, else at least 30) go. The service roles cannot read or change it.
audit_settings = Table(
    "audit_settings",
    metadata,
    Column("id", SmallInteger, primary_key=True, autoincrement=False),
    Column("retention_days", Integer, nullable=False, server_default=text("365")),
    CheckConstraint("id = 1", name="one_row"),
    CheckConstraint("retention_days = 0 OR retention_days BETWEEN 30 AND 36500", name="retention_days"),
)

TENANT_TABLES = tuple(t for t in metadata.sorted_tables if t.info.get("tenant_scoped"))
