"""backups: add the ``health`` status column

Adds each backup's health: ``healthy``, ``quarantined`` when a check found the
archive corrupt, or ``unknown`` when nothing has checked it. The server default
makes every existing row ``unknown``.

Revision ID: 0015_backup_health
Revises: 0014_refresh_token_reason
Create Date: 2026-06-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_backup_health"
down_revision: str | None = "0014_refresh_token_reason"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_backup_health"
_CHECK = "health IN ('healthy', 'quarantined', 'unknown')"


def upgrade() -> None:
    op.add_column(
        "backup",
        sa.Column(
            "health",
            sa.String(),
            nullable=False,
            server_default="unknown",
        ),
    )
    op.create_check_constraint(_CONSTRAINT, "backup", _CHECK)


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "backup", type_="check")
    op.drop_column("backup", "health")
