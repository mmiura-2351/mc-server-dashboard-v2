"""server: mark a server whose delete got past its working-set prune

A delete packs the working set into ``final.tar.gz``, removes the unpacked tree, and
then deletes the row. If the row delete fails, a new working set must not be written:
the retried delete would pack it over ``final.tar.gz``, the only copy of the world.

``deletion_incomplete`` is set, in a transaction of its own, once the pack is durable
and before the tree is removed. While it is set, a write to the working set, a start
and an export are refused. Nothing clears it: the retried delete takes the row.
Existing rows read ``false``.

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
