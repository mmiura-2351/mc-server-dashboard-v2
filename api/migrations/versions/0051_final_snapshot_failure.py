"""server: record a stop's final snapshot that failed, and its Worker

Issue #3977 (item 2, owner decision of 2026-11-30): a stop whose final snapshot
failed was released with only a log line to say so, and the server then read
like one whose world was stored.

``final_snapshot_failure`` is the reason: the status the Worker answered, or
``not_sent`` / ``not_connected`` where no Worker answered.
``final_snapshot_failed_worker_id`` is the Worker that still holds the working
set. Both are written together by the release made without the snapshot, and
set to NULL again by the next published snapshot of the server or by its next
``running``. The reason carries no CHECK: it is the control plane's status
vocabulary, and a value refused here would fail the release.

No backfill: the past failures are only in the logs, so every row reads NULL.

Downgrade drops both columns.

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
