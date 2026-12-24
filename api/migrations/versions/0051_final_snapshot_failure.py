"""server: record a stop's final snapshot that failed, and its Worker

``final_snapshot_failure`` is why a stop's final snapshot failed, and
``final_snapshot_failed_worker_id`` is the Worker that still holds that working set
(DATABASE.md Section 7). The reason has no CHECK: it comes from the control plane's
statuses, and refusing a new one would fail the write that releases the server.

No backfill: past failures are only in the logs.

Revision ID: 0051_final_snapshot_failure
Revises: 0050_server_crash_reason_launch
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0051_final_snapshot_failure"
down_revision: str | None = "0050_server_crash_reason_launch"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server", sa.Column("final_snapshot_failure", sa.String(), nullable=True)
    )
    op.add_column(
        "server",
        sa.Column("final_snapshot_failed_worker_id", UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server", "final_snapshot_failed_worker_id")
    op.drop_column("server", "final_snapshot_failure")
