"""server: mark a server whose backup restore has steps left

A restore publishes the backup's working set and then re-applies the platform's
``server.properties`` keys and reconciles the plugin rows. An API killed in between
left both undone with nothing to say so.

``restore_incomplete`` is set, in a transaction of its own, right before the publish,
and cleared once the last step is done. The next start of the API, or of the server,
finishes the steps of a server that has it set. Existing rows read ``false``.

Revision ID: 0065_server_restore_incomplete
Revises: 0064_plugin_mod_sides
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0065_server_restore_incomplete"
down_revision: str | None = "0064_plugin_mod_sides"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column(
            "restore_incomplete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("server", "restore_incomplete")
