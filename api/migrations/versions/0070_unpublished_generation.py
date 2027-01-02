"""servers: a group-file record's generation, and where an unanswered launch went

A row of ``server_group_sync_unpublished`` names the Worker whose working set holds
the file. ``generation`` is the store's working-set generation read once the launch
that named that Worker succeeded. A snapshot of that working set packed after the
launch, whose answer was lost, still shows in the store's stamp, as that Worker's
publish above ``generation``, and a start then drops the row: the store holds the
file.

``sent_to_worker_id``, on that table and on ``server_group_sync_pending``, names the
Worker a launch that hydrated it carried the row to, when the launch's answer never
came. A ``running`` report from that Worker then names it as the file's holder.

Existing rows keep NULL in both, so they stay as before.

Revision ID: 0070_unpublished_generation
Revises: 0069_group_sync_unpublished
Create Date: 2027-01-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0070_unpublished_generation"
down_revision: str | None = "0069_group_sync_unpublished"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_group_sync_unpublished",
        sa.Column("generation", sa.BigInteger(), nullable=True),
    )
    for table in ("server_group_sync_pending", "server_group_sync_unpublished"):
        op.add_column(
            table,
            sa.Column(
                "sent_to_worker_id", postgresql.UUID(as_uuid=True), nullable=True
            ),
        )


def downgrade() -> None:
    for table in ("server_group_sync_pending", "server_group_sync_unpublished"):
        op.drop_column(table, "sent_to_worker_id")
    op.drop_column("server_group_sync_unpublished", "generation")
