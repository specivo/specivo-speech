"""The audit log: who changed what, append-only, with an owner-only retention policy.

Revision ID: 0007_audit_log
Revises: 0006_job_trace

- ``audit_log``: one row per audited action (key and tenant changes, webhook endpoint
  changes and automatic disabling, deletions through the API, purges, retention runs,
  migrations and grants). ``id`` (always generated), ``at`` (the database clock) and
  ``db_role`` (``current_user``) are set by the database; the service roles get INSERT on
  the other columns only (``store.roles``), and UPDATE, DELETE or TRUNCATE on none.
- ``audit_settings``: one row, ``retention_days`` (365; 0 keeps every row, else 30 to
  36500). Read and written by the schema owner only.
- ``audit_log_expire(batch integer)``: ``SECURITY DEFINER`` (runs as the owner), with a
  fixed ``search_path``; deletes at most ``batch`` (1 to 10000) of the oldest rows older
  than ``audit_settings.retention_days`` (never younger than 30 days), records how many
  in an ``audit_log.expired`` row, and returns the count. ``EXECUTE`` is revoked from
  ``PUBLIC``; the housekeeper's role is granted it. The only way a service deletes audit
  rows.

PostgreSQL only beyond the tables (the function). Self-contained: frozen types, every
constraint named in full. The downgrade drops the function and both tables (and every
audit row).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_audit_log"
down_revision = "0006_job_trace"
branch_labels = None
depends_on = None

UUID = sa.Uuid(as_uuid=True)
TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")
JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

EXPIRE_FUNCTION = """
CREATE FUNCTION audit_log_expire(batch integer) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keep_days integer;
    removed integer;
BEGIN
    SELECT s.retention_days INTO keep_days FROM public.audit_settings s WHERE s.id = 1;
    IF keep_days IS NULL OR keep_days = 0 THEN
        RETURN 0;
    END IF;
    keep_days := greatest(keep_days, 30);
    DELETE FROM public.audit_log a
    WHERE a.id IN (
        SELECT o.id FROM public.audit_log o
        WHERE o.at < now() - make_interval(days => keep_days)
        ORDER BY o.at
        LIMIT least(greatest(coalesce(batch, 1), 1), 10000)
    );
    GET DIAGNOSTICS removed = ROW_COUNT;
    IF removed > 0 THEN
        INSERT INTO public.audit_log (actor_kind, action, details)
        VALUES ('system', 'audit_log.expired', jsonb_build_object('rows', removed, 'retention_days', keep_days));
    END IF;
    RETURN removed;
END
$$
"""


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", BIGINT, sa.Identity(always=True), nullable=False),
        sa.Column("at", TIMESTAMP, nullable=False, server_default=sa.text("now()")),
        sa.Column("db_role", sa.Text, nullable=False, server_default=sa.text("CURRENT_USER")),
        sa.Column("tenant_id", UUID, nullable=True),
        sa.Column("actor_kind", sa.Text, nullable=False),
        sa.Column("actor_key_id", UUID, nullable=True),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("target_kind", sa.Text, nullable=True),
        sa.Column("target_id", sa.Text, nullable=True),
        sa.Column("ip", sa.Text, nullable=True),
        sa.Column("request_id", sa.Text, nullable=True),
        sa.Column("details", JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.CheckConstraint("actor_kind IN ('key', 'cli', 'system')", name=op.f("ck_audit_log_actor_kind")),
        sa.CheckConstraint("action ~ '^[a-z][a-z_]*\\.[a-z][a-z_]*$'", name=op.f("ck_audit_log_action_format")),
        sa.CheckConstraint(
            "length(coalesce(target_kind, '')) <= 40 AND length(coalesce(target_id, '')) <= 100 "
            "AND length(coalesce(ip, '')) <= 64 AND length(coalesce(request_id, '')) <= 128",
            name=op.f("ck_audit_log_lengths"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index(op.f("ix_audit_log_at"), "audit_log", ["at"])
    op.create_index(op.f("ix_audit_log_tenant_id_id"), "audit_log", ["tenant_id", "id"])
    op.create_table(
        "audit_settings",
        sa.Column("id", sa.SmallInteger, autoincrement=False, nullable=False),
        sa.Column("retention_days", sa.Integer, nullable=False, server_default=sa.text("365")),
        sa.CheckConstraint("id = 1", name=op.f("ck_audit_settings_one_row")),
        sa.CheckConstraint(
            "retention_days = 0 OR retention_days BETWEEN 30 AND 36500", name=op.f("ck_audit_settings_retention_days")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_settings")),
    )
    op.execute("INSERT INTO audit_settings (id, retention_days) VALUES (1, 365)")
    if op.get_bind().dialect.name == "postgresql":
        op.execute(EXPIRE_FUNCTION)
        op.execute("REVOKE ALL ON FUNCTION audit_log_expire(integer) FROM PUBLIC")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION IF EXISTS audit_log_expire(integer)")
    op.drop_table("audit_settings")
    op.drop_index(op.f("ix_audit_log_tenant_id_id"), table_name="audit_log")
    op.drop_index(op.f("ix_audit_log_at"), table_name="audit_log")
    op.drop_table("audit_log")
