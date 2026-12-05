"""Quotas: the audio length of each job, for the admission control and the quotas.

Revision ID: 0005_quotas
Revises: 0004_retention

- ``jobs.audio_ms``: the job's audio in milliseconds, set at submit (the input's probed
  duration, or its size at ``ADMISSION_AUDIO_KBPS``) and replaced by the probe of the
  prepare stage. No index: it is summed over a tenant's open jobs, which
  ``ix_jobs_tenant_id_id_open`` finds, and over a pool's queued jobs (``ix_jobs_claim``).

Existing rows: nothing is backfilled. Jobs queued before the upgrade have no audio length
and count 0 towards the queued-audio limits until their prepare stage probes them.
The downgrade drops the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_quotas"
down_revision = "0004_retention"
branch_labels = None
depends_on = None

BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.add_column("jobs", sa.Column("audio_ms", BIGINT, nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "audio_ms")
