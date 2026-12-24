"""server_plugin: rewrite ``source_project_id`` for existing Floodgate installs

Data only. The GeyserMC catalog's project id for Floodgate is
``geysermc-floodgate``, since ``floodgate`` is a Modrinth project of its own. A row
from GeyserMC that still has ``floodgate`` would have its updates looked up on
Modrinth. A ``modrinth`` row with ``floodgate`` is correct and is not touched.

Downgrade sets every GeyserMC row back to ``floodgate``, one installed after the
upgrade included.

Revision ID: 0036_floodgate_slug_rewrite
Revises: 0035_plugin_source_unknown
Create Date: 2026-07-20
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0036_floodgate_slug_rewrite"
down_revision: str | None = "0035_plugin_source_unknown"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_SLUG = "floodgate"
_NEW_SLUG = "geysermc-floodgate"


def upgrade() -> None:
    op.execute(
        f"UPDATE server_plugin SET source_project_id = '{_NEW_SLUG}' "
        f"WHERE source_project_id = '{_OLD_SLUG}' AND source = 'geyser'"
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE server_plugin SET source_project_id = '{_OLD_SLUG}' "
        f"WHERE source_project_id = '{_NEW_SLUG}' AND source = 'geyser'"
    )
