"""core: record when this installation first had a store that carried its marker

``installation.store_marked_at`` is set once, when the API's startup claim finds or
writes a store owner marker naming this installation, or when the claim command
writes one (STORAGE.md Section 4.3). Once it is set, an API start never claims a
store that has no marker: that store may stand in for one that is away, such as an
absent mount or a wrong path or bucket.

The existing row keeps NULL, and gets the time at the API's first start that finds
its own marker.

Revision ID: 0071_installation_store_marked
Revises: 0070_unpublished_generation
Create Date: 2027-01-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0071_installation_store_marked"
down_revision: str | None = "0070_unpublished_generation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "installation",
        sa.Column("store_marked_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("installation", "store_marked_at")
