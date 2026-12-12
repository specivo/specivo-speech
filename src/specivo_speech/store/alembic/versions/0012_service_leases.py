"""Run leases: one row per deployment-wide periodic run (the housekeeper's sweeps).

Revision ID: 0012_service_leases
Revises: 0011_remote_engines

Adds ``service_leases`` (``name`` the run, ``holder`` the process that holds it,
``acquired_at`` and ``expires_at`` on the database's clock). It replaces the session
advisory locks the blob and retention sweeps held before, which a transaction pooler
breaks. A plain table: no PostgreSQL-only type, default or function, so it runs on SQLite
as well. No existing rows; the downgrade drops the table (a lease held then is simply gone).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_service_leases"
down_revision = "0011_remote_engines"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True).with_variant(sa.String(26), "sqlite")


def upgrade() -> None:
    op.create_table(
        "service_leases",
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("holder", sa.Text, nullable=False),
        sa.Column("acquired_at", TIMESTAMP, nullable=False),
        sa.Column("expires_at", TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_service_leases")),
    )


def downgrade() -> None:
    op.drop_table("service_leases")
