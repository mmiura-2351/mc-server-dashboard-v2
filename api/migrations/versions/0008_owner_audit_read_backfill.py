"""community: backfill audit:read onto existing preset Owner roles

The Owner role of a new community is seeded with every community permission. The
preset Owner roles created before ``audit:read`` existed lack it, so the upgrade
adds it to each. No other role is touched.

Downgrade removes the code from every preset Owner role. It cannot tell a code
this migration added from one the role was seeded with.

Revision ID: 0008_owner_audit_read_backfill
Revises: 0007_audit_log
Create Date: 2026-06-04
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0008_owner_audit_read_backfill"
down_revision: str | None = "0007_audit_log"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERMISSION = "audit:read"
_OWNER_ROLE_NAME = "Owner"


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE role
        SET permissions = array_append(permissions, '{_PERMISSION}')
        WHERE is_preset = true
          AND name = '{_OWNER_ROLE_NAME}'
          AND NOT ('{_PERMISSION}' = ANY(permissions))
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        UPDATE role
        SET permissions = array_remove(permissions, '{_PERMISSION}')
        WHERE is_preset = true
          AND name = '{_OWNER_ROLE_NAME}'
          AND '{_PERMISSION}' = ANY(permissions)
        """
    )
