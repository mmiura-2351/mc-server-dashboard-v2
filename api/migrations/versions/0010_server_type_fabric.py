"""servers: widen ``ck_server_type`` to fabric and spigot

Recreates the ``server_type`` CHECK of 0005 with ``fabric`` and ``spigot`` added.

Downgrade restores the three-value CHECK, and fails while a ``fabric`` or
``spigot`` row exists.

Revision ID: 0010_server_type_fabric
Revises: 0009_server_game_port
Create Date: 2026-06-05
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0010_server_type_fabric"
down_revision: str | None = "0009_server_game_port"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_server_type"
_NEW_CHECK = "server_type IN ('vanilla', 'paper', 'fabric', 'forge', 'spigot')"
_OLD_CHECK = "server_type IN ('vanilla', 'paper', 'forge')"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "server", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server", _NEW_CHECK)


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "server", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server", _OLD_CHECK)
