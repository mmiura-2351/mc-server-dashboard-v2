"""resource_grant: a grant names a server of its own community

``resource_grant.resource_id`` referenced ``server.id`` and
``resource_grant.community_id`` referenced ``community.id``, two independent
keys, so the schema admitted a grant in one community on another community's
server. Grant creation refused one, but the community-deletion and
account-deletion lock orders rely on no such row existing at all.

Both keys are replaced by one composite foreign key,
``(resource_id, community_id)`` -> ``server(id, community_id)``
``ON DELETE CASCADE``, backed by the new ``uq_server_id_community``. It keeps
the name ``fk_resource_grant_resource_id_server``: deleting a server still
removes its grants, and an INSERT naming a server that is gone, or one of
another community, fails it. The community is still a parent of every grant,
through the grant's membership and its server.

No data changes. The upgrade refuses to run while a grant names a server of
another community, and names the count; such a row is the inconsistency this
migration forbids, and deciding what it should become is left to the operator.

Downgrade restores both single-column keys and drops the unique constraint.

Revision ID: 0061_grant_server_community
Revises: 0060_drop_refresh_expiry_index
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0061_grant_server_community"
down_revision: str | None = "0060_drop_refresh_expiry_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SERVER_FK = "fk_resource_grant_resource_id_server"
_COMMUNITY_FK = "fk_resource_grant_community_id_community"
_SERVER_KEY = "uq_server_id_community"


def upgrade() -> None:
    count = (
        op.get_bind()
        .execute(
            text(
                "SELECT count(*) FROM resource_grant g JOIN server s "
                "ON s.id = g.resource_id WHERE s.community_id <> g.community_id"
            )
        )
        .scalar()
    )
    if count != 0:
        raise RuntimeError(
            f"Cannot add {_SERVER_FK}: {count} resource_grant row(s) name a "
            "server of another community"
        )
    op.create_unique_constraint(_SERVER_KEY, "server", ["id", "community_id"])
    op.drop_constraint(_SERVER_FK, "resource_grant", type_="foreignkey")
    op.drop_constraint(_COMMUNITY_FK, "resource_grant", type_="foreignkey")
    op.create_foreign_key(
        _SERVER_FK,
        "resource_grant",
        "server",
        ["resource_id", "community_id"],
        ["id", "community_id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(_SERVER_FK, "resource_grant", type_="foreignkey")
    op.create_foreign_key(
        _COMMUNITY_FK,
        "resource_grant",
        "community",
        ["community_id"],
        ["id"],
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
    op.drop_constraint(_SERVER_KEY, "server", type_="unique")
