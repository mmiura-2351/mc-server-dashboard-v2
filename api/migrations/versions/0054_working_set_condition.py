"""server: record a snapshot publish the data plane refused for its working set

``working_set_condition`` is why the server's last snapshot was refused for its working
set: ``working_set_incomplete``, when it lost region files that the stored copy has, or
``working_set_corrupt``. ``working_set_missing_regions`` is what the refusal of an
incomplete set named, ``{affected_count, directories: [{directory, missing}],
truncated}``, and NULL otherwise (DATABASE.md Section 7).

No backfill: past refusals are only in the logs.

Revision ID: 0054_working_set_condition
Revises: 0053_rowless_backup_archive
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0054_working_set_condition"
down_revision: str | None = "0053_rowless_backup_archive"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server", sa.Column("working_set_condition", sa.String(), nullable=True)
    )
    op.create_check_constraint(
        "ck_server_working_set_condition",
        "server",
        "working_set_condition IN ('working_set_incomplete', 'working_set_corrupt')",
    )
    op.add_column(
        "server",
        sa.Column("working_set_missing_regions", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server", "working_set_missing_regions")
    op.drop_column("server", "working_set_condition")
