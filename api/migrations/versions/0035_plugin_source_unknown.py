"""server_plugin: widen ``ck_server_plugin_source`` to ``unknown``

Recreates the ``source`` CHECK of 0033 with ``unknown`` added, for a jar found by a
backup restore whose origin no checksum match recovers.

Downgrade restores the three-value CHECK, which an ``unknown`` row would violate, so
it first sets those rows to ``local``.

Revision ID: 0035_plugin_source_unknown
Revises: 0034_game_session_source
Create Date: 2026-07-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0035_plugin_source_unknown"
down_revision: str | None = "0034_game_session_source"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_server_plugin_source"
_NEW_CHECK = "source IN ('local', 'modrinth', 'geyser', 'unknown')"
_OLD_CHECK = "source IN ('local', 'modrinth', 'geyser')"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "server_plugin", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server_plugin", _NEW_CHECK)


def downgrade() -> None:
    op.execute("UPDATE server_plugin SET source = 'local' WHERE source = 'unknown'")
    op.drop_constraint(_CONSTRAINT, "server_plugin", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server_plugin", _OLD_CHECK)
