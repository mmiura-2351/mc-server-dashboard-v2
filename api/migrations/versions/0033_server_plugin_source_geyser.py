"""server_plugin: widen ``ck_server_plugin_source`` to ``geyser``

Recreates the ``source`` CHECK of 0019 with ``geyser`` added: GeyserMC's download
API, the source of the Floodgate build for Paper, which Modrinth does not carry.

Downgrade restores the two-value CHECK, which a ``geyser`` row would violate, so it
first sets those rows to ``modrinth``.

Revision ID: 0033_server_plugin_source_geyser
Revises: 0032_server_backup_retention
Create Date: 2026-07-14
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0033_server_plugin_source_geyser"
down_revision: str | None = "0032_server_backup_retention"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_server_plugin_source"
_NEW_CHECK = "source IN ('local', 'modrinth', 'geyser')"
_OLD_CHECK = "source IN ('local', 'modrinth')"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "server_plugin", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server_plugin", _NEW_CHECK)


def downgrade() -> None:
    op.execute("UPDATE server_plugin SET source = 'modrinth' WHERE source = 'geyser'")
    op.drop_constraint(_CONSTRAINT, "server_plugin", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server_plugin", _OLD_CHECK)
