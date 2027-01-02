"""servers: record the player-group files only a Worker's working set holds

A restart, and the reconciler's re-dispatch, write the owed ``ops.json`` /
``whitelist.json`` into the Worker's working set, not into the store. The store gets
them only when a snapshot of that set publishes. ``server_group_sync_unpublished``
holds one row per ``(server, kind)`` whose file such a launch wrote and no snapshot
has published yet, so a launch until then carries the file again over any working set
that may not hold it. ``worker_id`` names the Worker whose working set holds it, or is
null when none is known to; like ``server.assigned_worker_id`` it has no foreign key.
``token`` changes each time the row is recorded again, so a snapshot clears only the
row it read. Rows go with their server (``ON DELETE CASCADE``).

No backfill: which launches wrote a file that no snapshot has published since is not
recorded.

Revision ID: 0069_group_sync_unpublished
Revises: 0068_server_type_neoforge
Create Date: 2027-01-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0069_group_sync_unpublished"
down_revision: str | None = "0068_server_type_neoforge"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "server_group_sync_unpublished",
        sa.Column("server_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("token", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("worker_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.PrimaryKeyConstraint(
            "server_id", "kind", name="pk_server_group_sync_unpublished"
        ),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server.id"],
            name="fk_server_group_sync_unpublished_server_id_server",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "kind IN ('op', 'whitelist')",
            name="ck_server_group_sync_unpublished_kind",
        ),
    )


def downgrade() -> None:
    op.drop_table("server_group_sync_unpublished")
