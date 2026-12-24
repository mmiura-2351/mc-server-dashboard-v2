"""schedule: backup-only ``only_when_running`` payload flag

Adds a boolean to the payload of every ``backup`` schedule: whether it backs up only
while the server is running. An occurrence that finds the server stopped then records
a ``skipped`` run. ``ck_schedule_backup_only_when_running`` requires the key on a
backup row and refuses it on any other.

Existing backup schedules get the default, ``true``, and so stop backing up a
stopped server.

Downgrade drops the CHECK and removes the key.

Revision ID: 0037_backup_only_when_running
Revises: 0036_floodgate_slug_rewrite
Create Date: 2026-10-02
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0037_backup_only_when_running"
down_revision: str | None = "0036_floodgate_slug_rewrite"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_schedule_backup_only_when_running"
# Matches the model's rendering in ``schedule_models``. ``payload -> key IS
# NULL`` means the key is absent (a JSON null is a non-NULL jsonb), and ``IS NOT
# DISTINCT FROM`` makes a missing key on a backup row a violation rather than an
# UNKNOWN that passes.
_CHECK = (
    "CASE WHEN action = 'backup' "
    "THEN jsonb_typeof(payload -> 'only_when_running') "
    "IS NOT DISTINCT FROM 'boolean' "
    "ELSE payload -> 'only_when_running' IS NULL END"
)


def upgrade() -> None:
    op.execute(
        "UPDATE schedule SET payload = payload || "
        "jsonb_build_object('only_when_running', true) "
        "WHERE action = 'backup'"
    )
    op.create_check_constraint(_CONSTRAINT, "schedule", _CHECK)


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "schedule", type_="check")
    op.execute(
        "UPDATE schedule SET payload = payload - 'only_when_running' "
        "WHERE action = 'backup'"
    )
