"""server plugin catalog dependencies column

Adds the ``catalog_dependencies`` column to ``server_plugin``: the required
dependencies that a plugin's Modrinth version lists, keyed by ``project_id``. Many
mods declare them only there, not in the jar's manifest. Each entry carries the
project's ``slug`` and ``title``, so showing it needs no request to Modrinth.

Existing rows keep NULL, which the repository reads as an empty list, until the
plugin is installed again. The column is empty for a jar uploaded by hand.

Revision ID: 0023_server_plugin_catalog_deps
Revises: 0022_server_plugin_side
Create Date: 2026-06-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0023_server_plugin_catalog_deps"
down_revision: str | None = "0022_server_plugin_side"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column("catalog_dependencies", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server_plugin", "catalog_dependencies")
