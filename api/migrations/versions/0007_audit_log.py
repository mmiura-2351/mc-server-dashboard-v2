"""audit: audit_log

Creates the ``audit_log`` table (FR-AUD-1). ``actor_id``, ``community_id`` and
``target_id`` have no foreign keys, so a row outlives what it describes
(DATABASE.md Section 9).

Revision ID: 0007_audit_log
Revises: 0006_backups
Create Date: 2026-06-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_audit_log"
down_revision: str | None = "0006_backups"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("community_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("operation", sa.String(), nullable=False),
        sa.Column("target_type", sa.String(), nullable=True),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_audit_log"),
        sa.CheckConstraint(
            "outcome IN ('success', 'denied', 'error')",
            name="ck_audit_log_outcome",
        ),
    )
    # For a community's trail (FR-AUD-3).
    op.create_index(
        "ix_audit_log_community_id_created_at",
        "audit_log",
        ["community_id", "created_at"],
    )
    # For one user's actions (FR-AUD-3).
    op.create_index(
        "ix_audit_log_actor_id_created_at",
        "audit_log",
        ["actor_id", "created_at"],
    )
    # For the platform admin's view of every community (FR-AUD-3).
    op.create_index(
        "ix_audit_log_created_at",
        "audit_log",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_audit_log_created_at", table_name="audit_log")
    op.drop_index("ix_audit_log_actor_id_created_at", table_name="audit_log")
    op.drop_index("ix_audit_log_community_id_created_at", table_name="audit_log")
    op.drop_table("audit_log")
