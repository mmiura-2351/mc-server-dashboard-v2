"""server plugin side metadata column

Adds the ``side`` column to ``server_plugin``: where the jar is needed,
``server``, ``client`` or ``both``. A ``client`` jar is tracked and cached but never
placed in the server's working set. The server default makes every existing row
``both``, which keeps its jar in the working set.

Revision ID: 0022_server_plugin_side
Revises: 0021_server_plugin_manifest
Create Date: 2026-06-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022_server_plugin_side"
down_revision: str | None = "0021_server_plugin_manifest"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column(
            "side",
            sa.String(),
            nullable=False,
            server_default="both",
        ),
    )
    op.create_check_constraint(
        "ck_server_plugin_side",
        "server_plugin",
        "side IN ('server', 'client', 'both')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_server_plugin_side", "server_plugin", type_="check")
    op.drop_column("server_plugin", "side")
