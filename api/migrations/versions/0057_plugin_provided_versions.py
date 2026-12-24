"""server plugin: the version a jar declares, by each id it provides

A dependency's version range refers to the version the jar declares, which can differ
from ``version_number``, the catalog's label for it. ``provided_versions`` holds the
declared version for the jar's ``mod_identifier`` and for each id in ``provides``, read
from the jar at ingest. The version of an id it does not name is unknown.

Existing rows keep NULL, every version unknown, until their jar is ingested again. No
backfill: the jars are in the plugin cache, which a migration does not read.

Revision ID: 0057_plugin_provided_versions
Revises: 0056_server_working_set_torn
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0057_plugin_provided_versions"
down_revision: str | None = "0056_server_working_set_torn"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "server_plugin",
        sa.Column("provided_versions", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("server_plugin", "provided_versions")
