"""Tracing: the trace a job's work continues.

Revision ID: 0006_job_trace
Revises: 0005_quotas

- ``jobs.trace_parent``: the W3C ``traceparent`` of the request that created the job (the
  API's span with tracing on, else the client's own valid header), so the workers' spans
  join that trace, however much later they run. Null: none (no header and no tracing).
  Never read by a query: no index.

Existing rows keep null. The downgrade drops the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_job_trace"
down_revision = "0005_quotas"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("trace_parent", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "trace_parent")
