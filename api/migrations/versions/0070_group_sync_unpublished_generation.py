"""servers: the store generation a group-file record's holder was named at

A row of ``server_group_sync_unpublished`` names the Worker whose working set holds
the file. ``generation`` is the store's working-set generation read once the launch
that named that Worker succeeded. A snapshot of that working set packed after the
launch, whose answer was lost, still shows in the store's stamp, as that Worker's
publish above ``generation``, and a start then drops the row: the store holds the
file.

Existing rows keep NULL, which no stamp is above, so they stay until a snapshot's
answer clears them, as before.

Revision ID: 0070_group_sync_unpublished_generation
Revises: 0069_group_sync_unpublished
Create Date: 2027-01-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0070_group_sync_unpublished_generation"
down_revision: str | None = "0069_group_sync_unpublished"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_group_sync_unpublished",
        sa.Column("generation", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server_group_sync_unpublished", "generation")
