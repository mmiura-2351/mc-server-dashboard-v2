"""server plugin: the mod ids that each mod in a jar declares it provides

``provides`` lists the ids that a jar's own descriptor declares together with those of
the mods nested in it. Fabric Loader has to load a copy of each top-level mod, and no
separate copy of a mod id that the loaded one declares. ``aliases`` holds
``{mod id: [declared id, ...]}`` for the jar's mods, which tells the declared ids apart.

Existing rows keep NULL, which does not tell them apart, until their jar is ingested
again. No backfill: the jars are in the plugin cache, which a migration does not read.

Revision ID: 0063_plugin_aliases
Revises: 0062_game_port_off_rcon_port
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0063_plugin_aliases"
down_revision: str | None = "0062_game_port_off_rcon_port"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("server_plugin", sa.Column("aliases", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("server_plugin", "aliases")
