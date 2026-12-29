"""identity: user.active

Adds the account-lifecycle flag to ``user``. A deactivated account keeps its row,
so its audit history and the uniqueness of its username and email survive, but it
cannot authenticate. The server default makes every existing account active.

Revision ID: 0011_user_active
Revises: 0010_server_type_fabric
Create Date: 2026-06-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_user_active"
down_revision: str | None = "0010_server_type_fabric"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column(
            "active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade() -> None:
    op.drop_column("user", "active")
