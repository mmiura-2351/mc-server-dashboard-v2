"""backups: widen ``ck_backup_source`` to ``uploaded``

Recreates the ``source`` CHECK of 0006 with ``uploaded`` added, the source of an
archive brought in through the backup upload.

Downgrade restores the three-value CHECK, which an ``uploaded`` row would violate,
so it first sets those rows to ``manual``.

Revision ID: 0013_backup_source_uploaded
Revises: 0012_player_groups
Create Date: 2026-06-05
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0013_backup_source_uploaded"
down_revision: str | None = "0012_player_groups"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_backup_source"
_NEW_CHECK = "source IN ('manual', 'scheduled', 'event', 'uploaded')"
_OLD_CHECK = "source IN ('manual', 'scheduled', 'event')"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "backup", type_="check")
    op.create_check_constraint(_CONSTRAINT, "backup", _NEW_CHECK)


def downgrade() -> None:
    op.execute("UPDATE backup SET source = 'manual' WHERE source = 'uploaded'")
    op.drop_constraint(_CONSTRAINT, "backup", type_="check")
    op.create_check_constraint(_CONSTRAINT, "backup", _OLD_CHECK)
