"""servers: server.game_port

Adds the tracked Minecraft game port to ``server``. The column is nullable, so
existing rows keep a NULL port, and unique across the deployment. PostgreSQL
treats NULLs as distinct, so any number of rows can have no port.

Revision ID: 0009_server_game_port
Revises: 0008_owner_audit_read_backfill
Create Date: 2026-06-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_server_game_port"
down_revision: str | None = "0008_owner_audit_read_backfill"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column("game_port", sa.Integer(), nullable=True),
    )
    op.create_unique_constraint("uq_server_game_port", "server", ["game_port"])


def downgrade() -> None:
    op.drop_constraint("uq_server_game_port", "server", type_="unique")
    op.drop_column("server", "game_port")
