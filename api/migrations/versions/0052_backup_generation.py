"""backup: record the store generation a scheduled backup archived

Issue #4083 (owner decision of 2026-12-04, option A): a scheduled backup of a
server whose store had not changed wrote the same full archive every run, and
filled a production disk. A scheduled backup of a server at rest is now skipped
when the store is still at the generation of the server's newest scheduled
backup, so that backup's row has to carry the generation.

``generation`` is the store generation a scheduled backup read before it wrote
its archive. No other row carries it: the ``backup`` row had no such column, and
a ``schedule_run`` row records only an outcome and a sanitized detail.

No backfill: the generation of an existing archive is not known, so every row
reads NULL. A NULL never matches, so the first scheduled run after the upgrade
writes one archive, and the runs after it compare against that one.

Downgrade drops the column.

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
