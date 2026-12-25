"""server plugin: the ids a jar itself declares it provides

``provides`` lists the aliases a Fabric or Quilt jar declares together with the ids of
the mods nested in it. Fabric Loader loads the jar in place of any separate copy of an
alias, while a nested mod gives way to one, so ``aliases`` names the declared ones.

Existing rows keep NULL, which does not tell the two apart, until their jar is ingested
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
