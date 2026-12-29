"""backup: record when the reclaim first saw an archive with no row

The reclaim of archives without a backup row deletes one only after a grace. An archive
can lose its row long after it was stored, so the grace cannot count from its store
time.

``rowless_backup_archive`` holds the time a pass first saw each such archive of a live
server. A pass removes the server's records of every other archive: one that a row names
again, or one that is gone. Rows go with their server (``ON DELETE CASCADE``).

No backfill: each archive without a row gets the whole grace from the first pass after
the upgrade.

Revision ID: 0053_rowless_backup_archive
Revises: 0052_backup_generation
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0053_rowless_backup_archive"
down_revision: str | None = "0052_backup_generation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "rowless_backup_archive",
        sa.Column("storage_ref", sa.String(), nullable=False),
        sa.Column("server_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("storage_ref", name="pk_rowless_backup_archive"),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server.id"],
            name="fk_rowless_backup_archive_server_id_server",
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.drop_table("rowless_backup_archive")
