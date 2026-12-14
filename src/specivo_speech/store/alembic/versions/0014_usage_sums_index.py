"""The index of the usage sums holds what they read.

Revision ID: 0014_usage_sums_index
Revises: 0013_reservations_and_parking

``ix_usage_records_tenant_id_at`` gains ``kind`` and ``audio_ms`` (as key columns: SQLite has
no INCLUDE), so the audio quotas' day and month sums, which run while a submit holds its
tenant's row lock, read the index only.

Locks (PostgreSQL): building the new index blocks writes to ``usage_records``, dropping the old
one reads too, until the commit. Alembic runs a whole upgrade in one transaction, so the locks
of the revisions before this one in the same upgrade (0013: ``jobs``, exclusively) are held
while this index builds: stop the services for the upgrade.
"""

from __future__ import annotations

from alembic import op

revision = "0014_usage_sums_index"
down_revision = "0013_reservations_and_parking"
branch_labels = None
depends_on = None

OLD = "ix_usage_records_tenant_id_at"
NEW = "ix_usage_records_tenant_id_at_kind_audio_ms"


def upgrade() -> None:
    op.create_index(op.f(NEW), "usage_records", ["tenant_id", "at", "kind", "audio_ms"])
    op.drop_index(op.f(OLD), table_name="usage_records")


def downgrade() -> None:
    op.create_index(op.f(OLD), "usage_records", ["tenant_id", "at"])
    op.drop_index(op.f(NEW), table_name="usage_records")
