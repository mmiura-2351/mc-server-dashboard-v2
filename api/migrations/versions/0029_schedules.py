"""scheduler: schedule + schedule_run

Creates the general scheduler's tables:

- ``schedule``: a server's recurring action, on a cron expression or a fixed
  interval (``ck_schedule_cadence_xor``), deleted with the server.
  ``UNIQUE(server_id, name)`` also serves as the ``server_id`` index.
  ``next_run_at`` is NULL exactly while the schedule is disabled.
- ``schedule_run``: one recorded run and its outcome, deleted with its schedule.

Revision ID: 0029_schedules
Revises: 0028_join_table_indexes
Create Date: 2026-07-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0029_schedules"
down_revision: str | None = "0028_join_table_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "schedule",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("cron", sa.String(), nullable=True),
        sa.Column("interval_seconds", sa.Integer(), nullable=True),
        sa.Column("timezone", sa.String(), nullable=False, server_default="UTC"),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        # No FK, so the row survives the actor's deletion (DATABASE.md Section 9).
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_schedule"),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server.id"],
            name="fk_schedule_server_id_server",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("server_id", "name", name="uq_schedule_server_id_name"),
        sa.CheckConstraint(
            "action IN ('command', 'start', 'stop', 'restart', 'backup')",
            name="ck_schedule_action",
        ),
        sa.CheckConstraint(
            "(cron IS NULL) != (interval_seconds IS NULL)",
            name="ck_schedule_cadence_xor",
        ),
    )
    # For the runner's poll of due schedules.
    op.create_index(
        "ix_schedule_next_run_at",
        "schedule",
        ["next_run_at"],
        postgresql_where=sa.text("enabled"),
    )
    op.create_table(
        "schedule_run",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("schedule_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("detail", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_schedule_run"),
        sa.ForeignKeyConstraint(
            ["schedule_id"],
            ["schedule.id"],
            name="fk_schedule_run_schedule_id_schedule",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "outcome IN ('success', 'failure', 'skipped')",
            name="ck_schedule_run_outcome",
        ),
    )
    # For listing a schedule's runs newest-first; the leading column also serves
    # the FK's cascade.
    op.create_index(
        "ix_schedule_run_schedule_id_started_at",
        "schedule_run",
        ["schedule_id", "started_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_schedule_run_schedule_id_started_at", table_name="schedule_run")
    op.drop_table("schedule_run")
    op.drop_index("ix_schedule_next_run_at", table_name="schedule")
    op.drop_table("schedule")
