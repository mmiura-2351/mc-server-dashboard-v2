"""server: widen ``ck_server_crash_reason`` to the server-process crash reasons

Recreates the CHECK of 0046 with the two reasons for a crash of the server process
itself: ``java_incompatible``, when the selected Java runtime refused the server, and
``out_of_memory``, when the kernel killed it.

Downgrade restores the three-value CHECK, which a row with a new reason would violate,
so it first sets those reasons to NULL, for an unclassified crash.

Revision ID: 0050_server_crash_reason_launch
Revises: 0049_server_creation_incomplete
Create Date: 2026-11-29
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0050_server_crash_reason_launch"
down_revision: str | None = "0049_server_creation_incomplete"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_server_crash_reason"
_NEW_CHECK = (
    "crash_reason IN ('forge_install_failed', 'forge_install_out_of_memory', "
    "'forge_install_java_incompatible', 'java_incompatible', 'out_of_memory')"
)
_OLD_CHECK = (
    "crash_reason IN ('forge_install_failed', 'forge_install_out_of_memory', "
    "'forge_install_java_incompatible')"
)


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "server", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server", _NEW_CHECK)


def downgrade() -> None:
    op.execute(
        "UPDATE server SET crash_reason = NULL "
        "WHERE crash_reason IN ('java_incompatible', 'out_of_memory')"
    )
    op.drop_constraint(_CONSTRAINT, "server", type_="check")
    op.create_check_constraint(_CONSTRAINT, "server", _OLD_CHECK)
