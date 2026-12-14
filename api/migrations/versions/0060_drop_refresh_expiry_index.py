"""refresh_token: drop the unused partial index on ``expires_at``

Issue #4829: ``ix_refresh_token_expires_at`` was declared "for expiry sweeps",
but no sweep existed, and its ``revoked_at IS NULL`` predicate could not serve
one: the sweep added with this migration deletes every row past its
``expires_at``, revoked or not, and most such rows are revoked by rotation.
Nothing replaces the index: the sweep runs once an hour and reads the whole
table, which costs less than an index write on every login and refresh.

Downgrade recreates the partial index.

Revision ID: 0060_drop_refresh_expiry_index
Revises: 0059_server_deletion_incomplete
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0060_drop_refresh_expiry_index"
down_revision: str | None = "0059_server_deletion_incomplete"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("ix_refresh_token_expires_at", table_name="refresh_token")


def downgrade() -> None:
    op.create_index(
        "ix_refresh_token_expires_at",
        "refresh_token",
        ["expires_at"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
