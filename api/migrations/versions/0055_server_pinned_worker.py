"""server: the Worker a platform admin pinned the server to

Issue #4096 (owner decisions of 2026-12-04): a server may name the Worker it
runs on. ``pinned_worker_id`` is that Worker; NULL is automatic placement. A
pinned server is placed only on its Worker, and a start that Worker cannot
take answers ``409 pinned_worker_unavailable``.

No FK, as ``assigned_worker_id``: there is no ``worker`` table (DATABASE.md
Section 7). No backfill: every existing server stays on automatic placement.

Downgrade drops the column.

Revision ID: 0055_server_pinned_worker
Revises: 0054_working_set_condition
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0055_server_pinned_worker"
down_revision: str | None = "0054_working_set_condition"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server",
        sa.Column("pinned_worker_id", UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server", "pinned_worker_id")
