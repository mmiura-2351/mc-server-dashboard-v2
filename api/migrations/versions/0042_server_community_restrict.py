"""server: a community holding a server cannot be deleted

The foreign key ``fk_server_community_id_community`` changes from ``ON DELETE
CASCADE`` to ``ON DELETE RESTRICT``. A cascade would delete the ``server`` rows, and
their backup rows with them, without what a server deletion does: the at-rest check,
the lifecycle lock and the storage retention. A community's servers are deleted
first, each through the server deletion.

The foreign key also orders the check against a concurrent server creation, whose
INSERT holds the community row ``FOR KEY SHARE`` until it commits.

Revision ID: 0042_server_community_restrict
Revises: 0041_server_group_sync_pending
Create Date: 2026-10-06
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0042_server_community_restrict"
down_revision: str | None = "0041_server_group_sync_pending"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FK = "fk_server_community_id_community"


def _recreate(ondelete: str) -> None:
    op.drop_constraint(_FK, "server", type_="foreignkey")
    op.create_foreign_key(
        _FK, "server", "community", ["community_id"], ["id"], ondelete=ondelete
    )


def upgrade() -> None:
    _recreate("RESTRICT")


def downgrade() -> None:
    _recreate("CASCADE")
