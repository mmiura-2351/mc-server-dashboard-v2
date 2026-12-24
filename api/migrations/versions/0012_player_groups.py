"""servers: player groups (op / whitelist) + server attachments

Creates the three tables for player groups (DATABASE.md Section 7):
``player_group``, a community's named group of one ``kind``; ``group_player``, its
players, keyed by ``player_uuid``; and ``server_group``, which attaches groups to
servers. Rows go with their community, group or server (``ON DELETE CASCADE``).

Also adds ``group:read`` and ``group:manage`` to the existing preset Owner roles,
as 0008 does for its code.

Revision ID: 0012_player_groups
Revises: 0011_user_active
Create Date: 2026-06-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_player_groups"
down_revision: str | None = "0011_user_active"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OWNER_ROLE_NAME = "Owner"
_NEW_PERMISSIONS = ("group:read", "group:manage")


def upgrade() -> None:
    op.create_table(
        "player_group",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("community_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_player_group"),
        sa.ForeignKeyConstraint(
            ["community_id"],
            ["community.id"],
            name="fk_player_group_community_id_community",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "community_id", "kind", "name", name="uq_player_group_community_kind_name"
        ),
        sa.CheckConstraint(
            "kind IN ('op', 'whitelist')",
            name="ck_player_group_kind",
        ),
    )
    op.create_table(
        "group_player",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("player_uuid", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_group_player"),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["player_group.id"],
            name="fk_group_player_group_id_player_group",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "group_id", "player_uuid", name="uq_group_player_group_uuid"
        ),
    )
    op.create_table(
        "server_group",
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.PrimaryKeyConstraint("group_id", "server_id", name="pk_server_group"),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["player_group.id"],
            name="fk_server_group_group_id_player_group",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server.id"],
            name="fk_server_group_server_id_server",
            ondelete="CASCADE",
        ),
    )

    for permission in _NEW_PERMISSIONS:
        op.execute(
            f"""
            UPDATE role
            SET permissions = array_append(permissions, '{permission}')
            WHERE is_preset = true
              AND name = '{_OWNER_ROLE_NAME}'
              AND NOT ('{permission}' = ANY(permissions))
            """
        )


def downgrade() -> None:
    for permission in _NEW_PERMISSIONS:
        op.execute(
            f"""
            UPDATE role
            SET permissions = array_remove(permissions, '{permission}')
            WHERE is_preset = true
              AND name = '{_OWNER_ROLE_NAME}'
              AND '{permission}' = ANY(permissions)
            """
        )
    op.drop_table("server_group")
    op.drop_table("group_player")
    op.drop_table("player_group")
