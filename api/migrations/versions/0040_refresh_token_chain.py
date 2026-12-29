"""refresh_token: group each sign-in session's tokens into a rotation chain

Adds ``chain_id``: a login starts a chain and each rotation's successor inherits it,
so a logout can revoke the whole sign-in session, a successor the client has not
received yet included, and none of the user's other sessions.

Existing rows record no lineage, so a rotated token and its successor look like two
sign-ins. A chain for each row would let a logout with the first leave the second
valid. Instead all of a user's existing tokens share one chain, derived from the user
id: a logout of one of those sessions revokes them all. Sessions started after the
upgrade get chains of their own.

Revision ID: 0040_refresh_token_chain
Revises: 0039_resource_grant_parent_fks
Create Date: 2026-10-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0040_refresh_token_chain"
down_revision: str | None = "0039_resource_grant_parent_fks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_refresh_token_chain_id"


def upgrade() -> None:
    op.add_column(
        "refresh_token",
        sa.Column("chain_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.execute(
        "UPDATE refresh_token "
        "SET chain_id = md5('mcsd-legacy-chain:' || user_id::text)::uuid"
    )
    op.alter_column("refresh_token", "chain_id", nullable=False)
    op.create_index(_INDEX, "refresh_token", ["chain_id"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="refresh_token")
    op.drop_column("refresh_token", "chain_id")
