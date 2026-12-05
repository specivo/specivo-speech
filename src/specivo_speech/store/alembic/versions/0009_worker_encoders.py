"""The ffmpeg encoders a media worker found at its start.

Revision ID: 0009_worker_encoders
Revises: 0008_webhook_routing

- ``workers.encoders``: the audio encoders the conversion presets need that the
  worker's ffmpeg has (``core.conversions.PRESET_ENCODERS``), found with
  ``ffmpeg -encoders`` at the start of a daemon that claims the ``media`` pool; null
  for a worker that did not look (no media pool, a release before 0.3.0, or a probe
  that failed). The API answers preset availability from the live workers' lists.

Existing rows: null (not checked), so every preset counts as available until a
worker of this release registers. Nothing is backfilled. The downgrade drops the
column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009_worker_encoders"
down_revision = "0008_webhook_routing"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("workers", sa.Column("encoders", JSON, nullable=True))


def downgrade() -> None:
    op.drop_column("workers", "encoders")
