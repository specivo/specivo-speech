"""The outbound tables (webhooks since 0.2.0, fetch by URL and vendor credentials since 0.4.0), on the schema's one
``MetaData``. ``store.tables`` re-exports them and its rules apply; import them from there."""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)

from specivo_speech.store.tables_base import TENANT, metadata
from specivo_speech.store.tables_base import check_in as _in
from specivo_speech.store.tables_base import created_at_column as _created_at
from specivo_speech.store.tables_base import tenant_fk as _tenant_fk
from specivo_speech.store.tables_base import updated_at_column as _updated_at
from specivo_speech.store.tables_base import uuid_column as _uuid
from specivo_speech.store.types import JSONType, UTCDateTime, utcnow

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

# The bucket of `test` and `redeliver` calls (``WEBHOOK_SENDS_PER_MINUTE``; added in 0.4.0): one
# row per tenant that made one, with the time its bucket is full again (``repos.webhook_sends``).
webhook_send_buckets = Table(
    "webhook_send_buckets",
    metadata,
    Column("tenant_id", Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), primary_key=True),
    Column("full_at", UTCDateTime(), nullable=False),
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


# Vendor credentials of remote engines (added in 0.4.0). A tenant's own credential for a
# vendor wins over the deployment's (``deployment_vendor_credentials``). The secret is sealed
# with SPEECH_SECRET_KEY (``core.secrets``, bound to the row): write-only, never answered.
VENDOR_PATTERN_SQL = "length(vendor) BETWEEN 1 AND 40"


def _credential_columns() -> list:
    return [
        Column("vendor", Text, nullable=False),
        Column("label", Text, nullable=True),
        # The base URL the adapter appends its path to (https; checked again at every call).
        Column("endpoint", Text, nullable=False),
        Column("region", Text, nullable=True),
        Column("sealed_secret", Text, nullable=False),
        _created_at(),
        _updated_at(),
        CheckConstraint(VENDOR_PATTERN_SQL, name="vendor_length"),
        CheckConstraint("label IS NULL OR length(label) <= 100", name="label_length"),
        CheckConstraint("length(endpoint) BETWEEN 1 AND 2048", name="endpoint_length"),
        CheckConstraint("region IS NULL OR length(region) BETWEEN 1 AND 40", name="region_length"),
    ]


vendor_credentials = Table(
    "vendor_credentials",
    metadata,
    _uuid("id", primary_key=True),
    _tenant_fk(),
    *_credential_columns(),
    UniqueConstraint("tenant_id", "id"),
    UniqueConstraint("tenant_id", "vendor"),
    info=TENANT,
)

# Deployment-wide credentials: no tenant (the operator's, ``specivo-speech remote``).
deployment_vendor_credentials = Table(
    "deployment_vendor_credentials",
    metadata,
    _uuid("id", primary_key=True),
    *_credential_columns(),
    UniqueConstraint("vendor"),
)
