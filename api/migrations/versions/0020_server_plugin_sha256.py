"""server plugin sha256: content-addressed cache column + index

Adds the ``sha256`` column to ``server_plugin``: the jar's address in the
content-addressed cache, where identical jars share one blob. Existing rows keep
NULL, for no cached blob.

The index on ``checksum_sha512`` serves the download cache, which maps the SHA-512
a catalog publishes to the cached ``sha256``.

Revision ID: 0020_server_plugin_sha256
Revises: 0019_server_plugins
Create Date: 2026-06-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_server_plugin_sha256"
down_revision: str | None = "0019_server_plugins"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column("sha256", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_server_plugin_checksum_sha512",
        "server_plugin",
        ["checksum_sha512"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_server_plugin_checksum_sha512",
        table_name="server_plugin",
    )
    op.drop_column("server_plugin", "sha256")
