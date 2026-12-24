"""backup: record the store generation a scheduled backup archived

``generation`` is the store generation that a scheduled backup read before it wrote its
archive. A scheduled backup of a server at rest is skipped while the store is still at
the generation of its newest usable scheduled backup (DATABASE.md Section 8). Other
backups have none.

No backfill: the generation of an existing archive is not known. A NULL never matches,
so the first scheduled run after the upgrade writes an archive.

Revision ID: 0052_backup_generation
Revises: 0051_final_snapshot_failure
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0052_backup_generation"
down_revision: str | None = "0051_final_snapshot_failure"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("backup", sa.Column("generation", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("backup", "generation")
