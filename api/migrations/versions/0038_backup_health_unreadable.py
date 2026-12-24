"""backup: widen ``ck_backup_health`` to ``unreadable``

Recreates the ``health`` CHECK of 0015 with ``unreadable`` added, for a backup whose
archive the integrity sweep could not read back. ``quarantined`` means that the
archived world is corrupt, and such a backup can still be restored with the
operator's override; an unreadable one cannot be restored.

Existing rows stay as they are: a ``quarantined`` one may mean either until the next
sweep, which checks every backup again. Setting them to ``unknown`` would make
backups known to be damaged look unchecked until then.

Downgrade restores the three-value CHECK, which an ``unreadable`` row would violate,
so it first sets those rows to ``quarantined``.

Revision ID: 0038_backup_health_unreadable
Revises: 0037_backup_only_when_running
Create Date: 2026-10-03
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0038_backup_health_unreadable"
down_revision: str | None = "0037_backup_only_when_running"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_backup_health"
_NEW_CHECK = "health IN ('healthy', 'quarantined', 'unreadable', 'unknown')"
_OLD_CHECK = "health IN ('healthy', 'quarantined', 'unknown')"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "backup", type_="check")
    op.create_check_constraint(_CONSTRAINT, "backup", _NEW_CHECK)


def downgrade() -> None:
    op.execute("UPDATE backup SET health = 'quarantined' WHERE health = 'unreadable'")
    op.drop_constraint(_CONSTRAINT, "backup", type_="check")
    op.create_check_constraint(_CONSTRAINT, "backup", _OLD_CHECK)
