"""game_session: add nullable ``source`` discriminator

Adds the ``source`` column to ``game_session``: the relay ingress path a session was
accepted on, ``java`` or ``bedrock``. NULL means the relay did not report one, as
for every existing row.

Revision ID: 0034_game_session_source
Revises: 0033_server_plugin_source_geyser
Create Date: 2026-07-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034_game_session_source"
down_revision: str | None = "0033_server_plugin_source_geyser"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("game_session", sa.Column("source", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("game_session", "source")
