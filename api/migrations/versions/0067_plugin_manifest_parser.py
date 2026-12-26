"""server plugin: which manifest parser read the row's facts

A plugin row keeps what the manifest parser made of its jar at ingest, so a fix of the
parser did not reach a plugin that was already installed.

``manifest_parser`` is a digest of that parser's source. The API reads the jars of rows
with another one again after it starts. Existing rows keep NULL, which is not known, so
theirs are read again too.

Revision ID: 0067_plugin_manifest_parser
Revises: 0066_plugin_previous
Create Date: 2026-12-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0067_plugin_manifest_parser"
down_revision: str | None = "0066_plugin_previous"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin", sa.Column("manifest_parser", sa.String(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("server_plugin", "manifest_parser")
