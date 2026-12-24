"""server: hold a server whose working set a Worker knows is torn

A Worker that finds a server's working set torn keeps it, and refuses to launch it or to
hydrate over it. The set may hold the only copy of the world, so the server must not
start anywhere until a platform administrator has recovered it.

``working_set_torn_worker_id`` is that Worker; NULL is no hold. It has no foreign key,
since there is no ``worker`` table (DATABASE.md Section 7).

No backfill: a Worker reports a torn set again at its next registration.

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
