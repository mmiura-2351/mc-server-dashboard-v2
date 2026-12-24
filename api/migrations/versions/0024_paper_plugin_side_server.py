"""Force side='server' for existing Paper plugins

Data only. Paper plugins run on the server only, but an existing one could
have the ``side`` default, ``both``.

Revision ID: 0024_paper_plugin_side_server
Revises: 0023_server_plugin_catalog_deps
Create Date: 2026-06-21
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0024_paper_plugin_side_server"
down_revision: str | None = "0023_server_plugin_catalog_deps"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE server_plugin SET side = 'server'
        WHERE server_id IN (SELECT id FROM server WHERE server_type = 'paper')
        AND side != 'server'
        """
    )


def downgrade() -> None:
    # Nothing records which rows the upgrade changed.
    pass
