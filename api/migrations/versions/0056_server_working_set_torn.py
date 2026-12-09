"""server: hold a server whose working set a Worker knows is torn

Issue #3204 (owner decisions of 2026-12-04 and 2026-12-08): a Worker that finds
a server's working set torn keeps it, and refuses to launch it or to hydrate
over it. The set may hold the only copy of the world, so the server must not
start anywhere until a platform administrator has recovered it.
``working_set_torn_worker_id`` is the Worker that holds the torn set; NULL is no
hold. A Worker's report or refusal sets it, and only the admin's clear sets it
back to NULL.

No FK, as ``assigned_worker_id``: there is no ``worker`` table (DATABASE.md
Section 7). No backfill: a set a Worker already knows is torn is reported again
at its next registration.

Downgrade drops the column.

Revision ID: 0056_server_working_set_torn
Revises: 0055_server_pinned_worker
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0056_server_working_set_torn"
down_revision: str | None = "0055_server_pinned_worker"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column("working_set_torn_worker_id", UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server", "working_set_torn_worker_id")
