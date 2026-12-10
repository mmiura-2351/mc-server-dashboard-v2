"""server: mark a server whose delete got past its working-set prune

Issue #4813: a delete packs the working set into ``final.tar.gz``, removes the
unpacked tree, and then deletes the row. When the row delete fails the row
stays, and a file write, a settings edit or a start on it made a new working
set. The retried delete then packed that over ``final.tar.gz``, and the world
the first attempt packed, its only copy, was gone.

``deletion_incomplete`` is set in a transaction of its own once the pack is
durable and before the prune removes anything. Nothing clears it: the row goes
with the retried delete. While it is set, every write to the working set, a
start and an export refuse the row.

No backfill beyond the column default: every existing row reads ``false``.

Downgrade drops the column.

Revision ID: 0059_server_deletion_incomplete
Revises: 0058_plugin_version_lists
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0059_server_deletion_incomplete"
down_revision: str | None = "0058_plugin_version_lists"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column(
            "deletion_incomplete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("server", "deletion_incomplete")
