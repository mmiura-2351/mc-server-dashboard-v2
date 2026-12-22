"""servers: widen ``ck_server_type`` to neoforge

NeoForge becomes a server type, so the CHECK admits ``neoforge`` beside the
four types 0025 left. The constraint keeps its ``ck_server_type`` name, and the
new clause lists the values in the model's order (``_SERVER_TYPES``), so the
model and the migrated schema render the same CHECK.

Downgrade refuses to run while a ``neoforge`` server exists, and names the
count; such a row would violate the restored four-value CHECK, and what it
should become is left to the operator.

Revision ID: 0063_server_type_neoforge
Revises: 0062_game_port_off_rcon_port
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0063_server_type_neoforge"
down_revision: str | None = "0062_game_port_off_rcon_port"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_server_type"
_NEW_CHECK = "server_type IN ('vanilla', 'paper', 'fabric', 'forge', 'neoforge')"
_OLD_CHECK = "server_type IN ('vanilla', 'paper', 'fabric', 'forge')"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "server", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server", _NEW_CHECK)


def downgrade() -> None:
    count = (
        op.get_bind()
        .execute(text("SELECT count(*) FROM server WHERE server_type = 'neoforge'"))
        .scalar()
    )
    if count != 0:
        raise RuntimeError(
            f"Cannot narrow {_CONSTRAINT}: {count} server row(s) are neoforge"
        )
    op.drop_constraint(_CONSTRAINT, "server", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server", _OLD_CHECK)
