"""server: mark an assignment whose Worker has not hydrated the server yet

``awaiting_hydrate`` is set while the assigned Worker is not known to hold the store's
working set. Its scratch may then be older than the store, and a snapshot of it would
replace the newer working set, so no snapshot is taken from that Worker and the data
plane refuses its publishes (DATABASE.md Section 7).

Existing rows read ``false``.

Revision ID: 0047_server_awaiting_hydrate
Revises: 0046_server_last_crash
Create Date: 2026-11-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0047_server_awaiting_hydrate"
down_revision: str | None = "0046_server_last_crash"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column(
            "awaiting_hydrate",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("server", "awaiting_hydrate")
