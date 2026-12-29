"""servers: server.bedrock_port

Adds the public Bedrock UDP port to ``server``. NULL means the server is not
Bedrock-enabled; there is no separate flag. The column is unique across the
deployment, and PostgreSQL treats NULLs as distinct, so any number of servers can
have no port.

Revision ID: 0027_server_bedrock_port
Revises: 0026_drop_execution_backend
Create Date: 2026-07-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027_server_bedrock_port"
down_revision: str | None = "0026_drop_execution_backend"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column("bedrock_port", sa.Integer(), nullable=True),
    )
    op.create_unique_constraint("uq_server_bedrock_port", "server", ["bedrock_port"])


def downgrade() -> None:
    op.drop_constraint("uq_server_bedrock_port", "server", type_="unique")
    op.drop_column("server", "bedrock_port")
