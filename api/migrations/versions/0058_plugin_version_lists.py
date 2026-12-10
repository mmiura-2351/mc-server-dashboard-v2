"""server plugin: every version each id is provided at

Issue #4745: a Fabric jar nests mods, and one jar, or a jar and its nested
mods, can provide the same id more than once, at different versions (Create
nests ``porting_lib_base`` at 2.3.12 and 2.3.13). Fabric Loader loads one copy
of an id, any one the requirements on it accept, so a dependency is met when
some copy is in its range, and a ``breaks`` fires only when every copy is. That
needs every copy's version, where ``0057`` kept one version an id.

``provided_versions`` changes from ``{id: version}`` to ``{id: [version, ...]}``.
Upgrade wraps each stored version in a list of one; NULL stays NULL. Downgrade
keeps the first version of each list.

Revision ID: 0058_plugin_version_lists
Revises: 0057_plugin_provided_versions
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0058_plugin_version_lists"
down_revision: str | None = "0057_plugin_provided_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE server_plugin
        SET provided_versions = (
            SELECT coalesce(
                jsonb_object_agg(
                    key,
                    CASE jsonb_typeof(value)
                        WHEN 'string' THEN jsonb_build_array(value)
                        ELSE value
                    END
                ),
                '{}'::jsonb
            )
            FROM jsonb_each(provided_versions)
        )
        WHERE jsonb_typeof(provided_versions) = 'object'
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE server_plugin
        SET provided_versions = (
            SELECT coalesce(
                jsonb_object_agg(
                    key,
                    CASE jsonb_typeof(value)
                        WHEN 'array' THEN value -> 0
                        ELSE value
                    END
                ),
                '{}'::jsonb
            )
            FROM jsonb_each(provided_versions)
            WHERE jsonb_typeof(value) <> 'array' OR jsonb_array_length(value) > 0
        )
        WHERE jsonb_typeof(provided_versions) = 'object'
        """
    )
