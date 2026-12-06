"""server: record a snapshot publish the data plane refused for its working set

Issue #900 (owner decisions of 2026-12-04 and 2026-12-06): the data plane's
missing-region gate refuses a snapshot publish ``422 working_set_incomplete``,
naming the lost region files, but only the Worker that published saw the
answer. Nothing on the row told the server's page that its snapshots are being
refused.

``working_set_condition`` is the refusal: one of the data plane's two 422
working-set reasons, ``working_set_incomplete`` or ``working_set_corrupt``. Its
CHECK (``ck_server_working_set_condition``, pinned on the model) admits both.
``working_set_missing_regions`` is what the 422 named of an incomplete set:
``{affected_count, directories: [{directory, missing}], truncated}``, bounded
by the data plane's caps (STORAGE.md Section 4.5), and NULL otherwise. Both
are written by the refused publish and set to NULL again by the next publish
that commits.

No backfill: the past refusals are only in the logs, so every row reads NULL.

Downgrade drops both columns, the CHECK with them.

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
