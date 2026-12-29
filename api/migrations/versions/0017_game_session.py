"""relay ingress: game_session table + session:read permission

Adds the ``game_session`` table (RELAY.md Section 14): one row per login session
the relay accepted, keyed on the ``id`` the relay mints, which is the idempotency
key of ``ReportSessions``.

``server_id``, ``hostname``, ``player_ip`` and ``started_at`` are nullable because
a ``SessionEnd`` can arrive before its ``SessionStart``: it creates a row with only
``id`` and ``ended_at``, and the start fills in the rest. ``username`` and
``player_uuid`` are what the client claimed at login (RELAY.md Section 8), and may
be NULL. ``ended_at`` is NULL while the session is open.

Also adds ``session:read`` to the existing preset Owner roles, as 0008 does for its
code.

Revision ID: 0017_game_session
Revises: 0016_relay_ingress
Create Date: 2026-06-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017_game_session"
down_revision: str | None = "0016_relay_ingress"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OWNER_ROLE_NAME = "Owner"
_NEW_PERMISSION = "session:read"


def upgrade() -> None:
    op.create_table(
        "game_session",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("hostname", sa.String(), nullable=True),
        sa.Column("player_ip", postgresql.INET(), nullable=True),
        sa.Column("username", sa.String(), nullable=True),
        sa.Column("player_uuid", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_game_session"),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server.id"],
            name="fk_game_session_server_id_server",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_game_session_server_id_started_at",
        "game_session",
        ["server_id", "started_at"],
    )

    op.execute(
        f"""
        UPDATE role
        SET permissions = array_append(permissions, '{_NEW_PERMISSION}')
        WHERE is_preset = true
          AND name = '{_OWNER_ROLE_NAME}'
          AND NOT ('{_NEW_PERMISSION}' = ANY(permissions))
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        UPDATE role
        SET permissions = array_remove(permissions, '{_NEW_PERMISSION}')
        WHERE is_preset = true
          AND name = '{_OWNER_ROLE_NAME}'
          AND '{_NEW_PERMISSION}' = ANY(permissions)
        """
    )
    op.drop_index("ix_game_session_server_id_started_at", table_name="game_session")
    op.drop_table("game_session")
