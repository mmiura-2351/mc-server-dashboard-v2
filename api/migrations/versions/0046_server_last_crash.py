"""server: store the last crash's reason and detail with the observed state

``crash_reason`` is the last crash's reason as the Worker classified it, NULL for an
unclassified one, and ``crash_detail`` is the Worker's text. The write that records
``crashed`` sets them, and the next write of any other state sets them to NULL.

No backfill: a server that crashed before the upgrade reads NULL in both until its
next crash.

Revision ID: 0046_server_last_crash
Revises: 0045_installation
Create Date: 2026-11-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0046_server_last_crash"
down_revision: str | None = "0045_installation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("server", sa.Column("crash_reason", sa.String(), nullable=True))
    op.add_column("server", sa.Column("crash_detail", sa.String(), nullable=True))
    op.create_check_constraint(
        "ck_server_crash_reason",
        "server",
        "crash_reason IN ('forge_install_failed', 'forge_install_out_of_memory', "
        "'forge_install_java_incompatible')",
    )


def downgrade() -> None:
    op.drop_column("server", "crash_detail")
    op.drop_column("server", "crash_reason")
