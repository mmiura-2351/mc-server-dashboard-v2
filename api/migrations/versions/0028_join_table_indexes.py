"""Add missing indexes on join tables

Indexes the foreign key columns that queries filter on and that the tables' primary
keys do not lead with:

- ``server_group.server_id``, for ``list_groups_for_server`` and
  ``list_groups_for_server_kind``
- ``server_resource_pack_assignments.resource_pack_id``, for
  ``list_assignments_for_pack``

Revision ID: 0028_join_table_indexes
Revises: 0027_server_bedrock_port
Create Date: 2026-07-07
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0028_join_table_indexes"
down_revision: str | None = "0027_server_bedrock_port"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_server_group_server_id",
        "server_group",
        ["server_id"],
    )
    op.create_index(
        "ix_srv_rp_assignments_resource_pack_id",
        "server_resource_pack_assignments",
        ["resource_pack_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_srv_rp_assignments_resource_pack_id",
        table_name="server_resource_pack_assignments",
    )
    op.drop_index(
        "ix_server_group_server_id",
        table_name="server_group",
    )
