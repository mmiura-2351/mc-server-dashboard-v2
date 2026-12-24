"""identity: refresh_token.revoked_reason

Records why a refresh token was revoked. Only a token revoked by rotation may be
used again within the reuse grace window. Without the cause, a token revoked as a
response to theft would be graced as well, and an attacker could present it within
the window.

The column is NULL while the token is not revoked. Rows revoked before this
migration also read NULL, so they are never graced.

Revision ID: 0014_refresh_token_reason
Revises: 0013_backup_source_uploaded
Create Date: 2026-06-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_refresh_token_reason"
down_revision: str | None = "0013_backup_source_uploaded"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "refresh_token",
        sa.Column("revoked_reason", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("refresh_token", "revoked_reason")
