"""server plugin: the side a jar's own descriptor names

``side`` says where the jar goes, and Modrinth or a user can set it to another side
than the jar's ``environment``. Fabric Loader skips a jar outside its own environment
before it reads the jars nested in it, so ``jar_side`` keeps what the jar says.

Existing rows keep NULL, read as no exclusion, until their jar is ingested again. No
backfill: the jars are in the plugin cache, which a migration does not read.

Revision ID: 0064_plugin_jar_side
Revises: 0063_plugin_aliases
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0064_plugin_jar_side"
down_revision: str | None = "0063_plugin_aliases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column("jar_side", sa.String(), nullable=True),
    )
    op.create_check_constraint(
        "ck_server_plugin_jar_side",
        "server_plugin",
        "jar_side IN ('server', 'client', 'both')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_server_plugin_jar_side", "server_plugin", type_="check")
    op.drop_column("server_plugin", "jar_side")
