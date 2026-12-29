"""servers: server.backup_retention

Adds the scheduled-backup retention policy to ``server`` (DATABASE.md Section 7).
NULL means no retention: scheduled backups accumulate. The domain's
``RetentionPolicy`` validates the shape of the JSON, not a CHECK.

Revision ID: 0032_server_backup_retention
Revises: 0031_retire_backup_interval
Create Date: 2026-07-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0032_server_backup_retention"
down_revision: str | None = "0031_retire_backup_interval"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column("backup_retention", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server", "backup_retention")
