"""server: mark a server whose creation has yet to finish

A create commits the server's row before it writes the working set. A creation that
fails part-way would leave a server that starts on an incomplete world, and Minecraft
would generate the chunks that are missing.

``creation_incomplete`` is set by the insert and cleared once the last write of the
working set has returned. While it is set, a start is refused. Existing rows read
``false``.

Revision ID: 0049_server_creation_incomplete
Revises: 0048_final_snapshot_refusal
Create Date: 2026-11-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0049_server_creation_incomplete"
down_revision: str | None = "0048_final_snapshot_refusal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column(
            "creation_incomplete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("server", "creation_incomplete")
