"""server plugin: the version a jar declares, by each id it provides

Issue #4743: a dependency's version range refers to the version the depended-on
jar declares (Fabric ``version``, Forge ``mods.toml`` ``version``). The
validator and the resolver compared it with ``version_number`` instead: the
catalog's label for the version, which can differ from the jar's own, and NULL
for a jar uploaded by hand. So a dependency present in range read as out of
range.

``provided_versions`` holds ``{id: version}`` for the jar's own
``mod_identifier`` and each id in ``provides``, parsed from the jar at ingest.
An id it does not name has an unknown version, which is never a finding.

Nullable, as ``0021`` and ``0023`` added the other manifest columns: a row
written before this migration keeps NULL, every version unknown, until its jar
is ingested again (an update, a re-install, or a restore that finds it changed).
No backfill: the jars live in the plugin cache, which a migration does not read.

Downgrade drops the column.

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
