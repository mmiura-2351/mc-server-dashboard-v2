"""scheduler permissions: backfill schedule:read/schedule:manage onto Owner

Adds ``schedule:read`` and ``schedule:manage`` to the existing preset Owner roles,
as 0008 does for its code.

Revision ID: 0030_schedule_permissions
Revises: 0029_schedules
Create Date: 2026-07-11
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0030_schedule_permissions"
down_revision: str | None = "0029_schedules"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OWNER_ROLE_NAME = "Owner"
_NEW_PERMISSIONS = ("schedule:read", "schedule:manage")


def upgrade() -> None:
    for perm in _NEW_PERMISSIONS:
        op.execute(
            f"""
            UPDATE role
            SET permissions = array_append(permissions, '{perm}')
            WHERE is_preset = true
              AND name = '{_OWNER_ROLE_NAME}'
              AND NOT ('{perm}' = ANY(permissions))
            """
        )


def downgrade() -> None:
    for perm in _NEW_PERMISSIONS:
        op.execute(
            f"""
            UPDATE role
            SET permissions = array_remove(permissions, '{perm}')
            WHERE is_preset = true
              AND name = '{_OWNER_ROLE_NAME}'
              AND '{perm}' = ANY(permissions)
            """
        )
