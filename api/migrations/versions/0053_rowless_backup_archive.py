"""backup: record when the reclaim first saw an archive with no row

Issue #4171 (owner decision of 2026-12-04, option A): the row-less archive
reclaim counted its grace from the archive's store time. An archive as old as
its backup that lost its row, to a false NotFound of the dangling-row repair or
to a database restore, was deleted by the next pass with no window to copy it
out.

``rowless_backup_archive`` holds one row per archive of a live server that no
backup row names, with the time a pass first saw it so. The grace counts from
that time. A pass records each such archive it lists, and removes the server's
record of every other archive: one a row names again, or one that is gone. Rows
go with their server (``ON DELETE CASCADE``).

No backfill: no pass has recorded anything yet, so each archive with no row at
the upgrade gets the whole grace from the first pass after it.

Downgrade drops the table.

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
