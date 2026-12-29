"""resource_grant: enforce the membership and server it belongs to

A grant names a member and a server. Without a foreign key to each, a member removal
or a server deletion that commits while a grant is being created leaves the grant
behind, and adding a removed member again would revive theirs (FR-MEM-3). This
migration adds both, ``ON DELETE CASCADE``:

- ``fk_resource_grant_membership_id_membership``: the new ``membership_id``, with
  ``(user_id, community_id)``, references ``membership(id, user_id, community_id)``.
  It names the membership row, not the reusable pair: a member removed and added
  again has a new row, so a grant checked against the old one cannot attach to it.
  The pair is in the key so that the grant's own ``user_id`` and ``community_id``,
  which the permission checker reads, equal the membership's.
- ``fk_resource_grant_resource_id_server``: ``resource_id`` references
  ``server.id``. ``server`` is the only ``resource_type`` the CHECK admits.

Rows that violate either are deleted first: the removal or deletion was meant to
revoke them. Every other row has one membership, which fills ``membership_id``.

Downgrade does not restore the deleted rows.

Revision ID: 0039_resource_grant_parent_fks
Revises: 0038_backup_health_unreadable
Create Date: 2026-10-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0039_resource_grant_parent_fks"
down_revision: str | None = "0038_backup_health_unreadable"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEMBERSHIP_FK = "fk_resource_grant_membership_id_membership"
_MEMBERSHIP_KEY = "uq_membership_id_user_community"
_SERVER_FK = "fk_resource_grant_resource_id_server"


def upgrade() -> None:
    op.execute(
        "DELETE FROM resource_grant g WHERE NOT EXISTS ("
        "SELECT 1 FROM membership m "
        "WHERE m.user_id = g.user_id AND m.community_id = g.community_id)"
    )
    op.execute(
        "DELETE FROM resource_grant g WHERE NOT EXISTS ("
        "SELECT 1 FROM server s WHERE s.id = g.resource_id)"
    )
    op.add_column(
        "resource_grant",
        sa.Column("membership_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.execute(
        "UPDATE resource_grant g SET membership_id = m.id FROM membership m "
        "WHERE m.user_id = g.user_id AND m.community_id = g.community_id"
    )
    op.alter_column("resource_grant", "membership_id", nullable=False)
    op.create_unique_constraint(
        _MEMBERSHIP_KEY, "membership", ["id", "user_id", "community_id"]
    )
    op.create_foreign_key(
        _MEMBERSHIP_FK,
        "resource_grant",
        "membership",
        ["membership_id", "user_id", "community_id"],
        ["id", "user_id", "community_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        _SERVER_FK,
        "resource_grant",
        "server",
        ["resource_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(_SERVER_FK, "resource_grant", type_="foreignkey")
    op.drop_constraint(_MEMBERSHIP_FK, "resource_grant", type_="foreignkey")
    op.drop_constraint(_MEMBERSHIP_KEY, "membership", type_="unique")
    op.drop_column("resource_grant", "membership_id")
