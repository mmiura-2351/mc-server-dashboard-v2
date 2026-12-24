"""schedule_run: widen ``ck_schedule_run_outcome`` to ``unknown``

Recreates the ``outcome`` CHECK of 0029 with ``unknown`` added, for an action that the
Worker did not confirm and that may still have run.

No backfill: the ``detail`` of an existing ``failure`` row does not tell a timeout
from a refusal.

Downgrade restores the three-value CHECK, which an ``unknown`` row would violate, so
it first sets those rows to ``failure``.

Revision ID: 0044_schedule_run_unknown
Revises: 0043_worker_drain
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0044_schedule_run_unknown"
down_revision: str | None = "0043_worker_drain"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_schedule_run_outcome"
_NEW_CHECK = "outcome IN ('success', 'failure', 'skipped', 'unknown')"
_OLD_CHECK = "outcome IN ('success', 'failure', 'skipped')"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "schedule_run", type_="check")
    op.create_check_constraint(_CONSTRAINT, "schedule_run", _NEW_CHECK)


def downgrade() -> None:
    op.execute("UPDATE schedule_run SET outcome = 'failure' WHERE outcome = 'unknown'")
    op.drop_constraint(_CONSTRAINT, "schedule_run", type_="check")
    op.create_check_constraint(_CONSTRAINT, "schedule_run", _OLD_CHECK)
