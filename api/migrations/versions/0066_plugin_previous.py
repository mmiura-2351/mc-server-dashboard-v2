"""server plugin: the row as it was before a change whose file step is not done

Install, update, enable, disable and side change commit the row before they write,
rename or delete the jar. An API killed in between left a row that did not match the
files, and nothing to tell it by: the old jar of an update stayed loaded with no row.

``previous`` commits with such a change and is cleared once the files are done. The next
start of the API, or of the server, keeps the change or takes it back by what the files
hold. Existing rows keep NULL: nothing is owed.

Revision ID: 0066_plugin_previous
Revises: 0065_server_restore_incomplete
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0066_plugin_previous"
down_revision: str | None = "0065_server_restore_incomplete"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column("previous", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server_plugin", "previous")
