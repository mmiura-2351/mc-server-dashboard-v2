"""fleet: persist the Workers an operator has drained

``worker_drain`` holds one row per Worker an operator has drained, so that the drain
survives an API restart. The API loads the rows at startup, and a Worker that
registers again comes back draining. ``worker_id`` has no foreign key, since there is
no ``worker`` table.

No backfill: earlier drains are only in the memory of the process that this upgrade
replaces.

Revision ID: 0043_worker_drain
Revises: 0042_server_community_restrict
Create Date: 2026-11-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0043_worker_drain"
down_revision: str | None = "0042_server_community_restrict"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "worker_drain",
        sa.Column("worker_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("drained_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("worker_id", name="pk_worker_drain"),
    )


def downgrade() -> None:
    op.drop_table("worker_drain")
