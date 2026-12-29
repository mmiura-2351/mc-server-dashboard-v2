"""server: record that the assigned Worker refused a stop's final snapshot

``final_snapshot_refusal`` is why the assigned Worker refused a stop's final snapshot,
``busy`` or ``unavailable``. The server keeps its Worker until a retry of the snapshot
gets any other answer, its Worker stays away a full grace, or an operator releases it.
This column is what tells such a hold from a snapshot still in progress.

Existing rows read NULL: no stop was held by a refusal before this column.

Revision ID: 0048_final_snapshot_refusal
Revises: 0047_server_awaiting_hydrate
Create Date: 2026-11-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0048_final_snapshot_refusal"
down_revision: str | None = "0047_server_awaiting_hydrate"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server", sa.Column("final_snapshot_refusal", sa.String(), nullable=True)
    )
    op.create_check_constraint(
        "ck_server_final_snapshot_refusal",
        "server",
        "final_snapshot_refusal IN ('busy', 'unavailable')",
    )


def downgrade() -> None:
    op.drop_column("server", "final_snapshot_refusal")
