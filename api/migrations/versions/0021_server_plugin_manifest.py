"""server plugin manifest metadata columns

Adds what a jar's own manifest declares to ``server_plugin``: ``mod_identifier``,
its id; ``provides``, the other ids it satisfies; ``dependencies``, what it requires
or conflicts with; and ``mc_versions``, the Minecraft versions it supports.

All are nullable: an existing row keeps NULL until its jar is ingested again, and
the repository reads a NULL JSON column as an empty list.

Revision ID: 0021_server_plugin_manifest
Revises: 0020_server_plugin_sha256
Create Date: 2026-06-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0021_server_plugin_manifest"
down_revision: str | None = "0020_server_plugin_sha256"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column("mod_identifier", sa.String(), nullable=True),
    )
    op.add_column(
        "server_plugin",
        sa.Column("provides", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "server_plugin",
        sa.Column("dependencies", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "server_plugin",
        sa.Column("mc_versions", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server_plugin", "mc_versions")
    op.drop_column("server_plugin", "dependencies")
    op.drop_column("server_plugin", "provides")
    op.drop_column("server_plugin", "mod_identifier")
