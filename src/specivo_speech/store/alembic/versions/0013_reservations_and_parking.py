"""Storage reservations, parked jobs and recognize calls in flight.

Revision ID: 0013_reservations_and_parking
Revises: 0012_service_leases

- ``jobs.reserved_bytes``: what an open conversion's or edit's outputs are expected to take.
  Null for the jobs already there (they count nothing until their outputs are stored).
- ``jobs.parked_at``: set on the queued jobs of a suspended tenant. ``ix_jobs_claim`` leaves
  parked jobs out, ``ix_jobs_parked`` holds them. The queued jobs of the tenants suspended now
  are parked here, since the tenant was suspended. ``run_after`` is untouched, so the downgrade
  only drops the column: those jobs then wait as before, skipped one by one by the claim.
- ``recognize_calls``: the audio of recognize calls in flight. The downgrade drops it.

No batch operation: SQLite adds and drops these columns in place (3.35 and newer), and a
rebuilt table would lose the descending key of ``ix_jobs_claim``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_reservations_and_parking"
down_revision = "0012_service_leases"
branch_labels = None
depends_on = None

BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")


def _claim_index(where: str) -> None:
    op.create_index(
        op.f("ix_jobs_claim"),
        "jobs",
        ["pool", sa.text("priority DESC"), "run_after", "id"],
        postgresql_where=sa.text(where),
        sqlite_where=sa.text(where),
    )


def upgrade() -> None:
    op.add_column("jobs", sa.Column("reserved_bytes", BIGINT, nullable=True))
    op.add_column("jobs", sa.Column("parked_at", TIMESTAMP, nullable=True))
    # Since the tenant's last change: its suspension, or later (an activation moves the jobs'
    # ``run_after`` on by the time since). One value per tenant, so its jobs keep their order.
    op.execute(
        "UPDATE jobs SET parked_at = (SELECT t.updated_at FROM tenants t WHERE t.id = jobs.tenant_id) "
        "WHERE status = 'queued' AND tenant_id IN (SELECT id FROM tenants WHERE status = 'suspended')"
    )
    op.drop_index(op.f("ix_jobs_claim"), table_name="jobs")
    _claim_index("status = 'queued' AND parked_at IS NULL")
    parked = sa.text("status = 'queued' AND parked_at IS NOT NULL")
    op.create_index(op.f("ix_jobs_parked"), "jobs", ["tenant_id"], postgresql_where=parked, sqlite_where=parked)

    op.create_table(
        "recognize_calls",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("audio_ms", BIGINT, nullable=False),
        sa.Column("expires_at", TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recognize_calls")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_recognize_calls_tenant_id_tenants"), ondelete="RESTRICT"
        ),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_recognize_calls_tenant_id_id")),
    )


def downgrade() -> None:
    op.drop_table("recognize_calls")
    op.drop_index(op.f("ix_jobs_parked"), table_name="jobs")
    op.drop_index(op.f("ix_jobs_claim"), table_name="jobs")
    _claim_index("status = 'queued'")
    op.drop_column("jobs", "parked_at")
    op.drop_column("jobs", "reserved_bytes")
