"""server plugin: every version each id is provided at

``provided_versions`` changes from ``{id: version}`` to ``{id: [version, ...]}``. A
Fabric jar can nest several copies of one mod, and the loader loads any one that the
requirements accept, so checking a range needs the version of every copy.

Upgrade wraps each stored version in a list of one. Downgrade keeps the first version
of each list.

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
