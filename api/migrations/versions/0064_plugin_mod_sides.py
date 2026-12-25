"""server plugin: the mods in a jar that are for one side only

``side`` says where the jar goes, and Modrinth or a user can set it to another side
than the jar's ``environment``. Fabric Loader skips a mod outside its own environment,
the jar's or a nested one, before it reads the jars nested in it, so ``mod_sides`` keeps
what each mod says.

Existing rows keep NULL, read as no exclusion, until their jar is ingested again. No
backfill: the jars are in the plugin cache, which a migration does not read.

Revision ID: 0064_plugin_mod_sides
Revises: 0063_plugin_aliases
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0064_plugin_mod_sides"
down_revision: str | None = "0063_plugin_aliases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column("mod_sides", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server_plugin", "mod_sides")
