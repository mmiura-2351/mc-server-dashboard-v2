"""SQLAlchemy ORM model for the ``server_plugin`` table (DATABASE.md Section 7).

Maps the ``server_plugin`` table: installed plugin/mod metadata for a server.
An adapter detail: the domain entity
(:class:`~mc_server_dashboard_api.servers.domain.plugin.ServerPlugin`) is
framework-free and is translated to/from this model in the repository. The
``server_id`` column FKs ``server`` (``ON DELETE CASCADE``); the
``loader_type`` and ``source`` CHECK constraints mirror the domain enums.
``installed_by`` is a plain nullable UUID (no FK), so the row survives the
actor's deletion.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from mc_server_dashboard_api.core.adapters.database import Base


class ServerPluginModel(Base):
    """Row of the ``server_plugin`` table (DATABASE.md Section 7)."""

    __tablename__ = "server_plugin"
    __table_args__ = (
        CheckConstraint(
            "loader_type IN ('mod', 'plugin')",
            name="ck_server_plugin_loader_type",
        ),
        CheckConstraint(
            "source IN ('local', 'modrinth', 'geyser', 'unknown')",
            name="ck_server_plugin_source",
        ),
        CheckConstraint(
            "side IN ('server', 'client', 'both')",
            name="ck_server_plugin_side",
        ),
        UniqueConstraint("server_id", "rel_path", name="uq_server_plugin_server_rel"),
        Index("ix_server_plugin_server_id", "server_id"),
        # Download-cache lookup: a Modrinth version's published sha512 -> cached sha256
        # content address, so the same version is not re-downloaded per server.
        Index("ix_server_plugin_checksum_sha512", "checksum_sha512"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    server_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("server.id", ondelete="CASCADE"),
        nullable=False,
    )
    rel_path: Mapped[str] = mapped_column(String, nullable=False)
    filename: Mapped[str] = mapped_column(String, nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    loader_type: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    source_project_id: Mapped[str | None] = mapped_column(String, nullable=True)
    source_version_id: Mapped[str | None] = mapped_column(String, nullable=True)
    version_number: Mapped[str | None] = mapped_column(String, nullable=True)
    checksum_sha512: Mapped[str | None] = mapped_column(String, nullable=True)
    # Content address for the content-addressed cache.
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    # No FK: a soft reference so the row survives the actor's deletion.
    installed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # Jar manifest metadata parsed at ingest: the uniform dependency source for local
    # uploads and Modrinth installs. Nullable: a row installed before these columns
    # keeps NULL until re-ingested; the repository maps a NULL JSON column to an empty
    # list.
    mod_identifier: Mapped[str | None] = mapped_column(String, nullable=True)
    provides: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # {mod id: [id, ...]} for the jar's own mod and each nested one, the ids in provides
    # that its descriptor declares. NULL is not known: a row written before the column,
    # or another loader's jar.
    aliases: Mapped[dict[str, list[str]] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # {id: [version, ...]} for the jar's own id and each id in provides, the versions
    # the jar and its nested mods declare. Nullable like the columns around it; the
    # repository maps NULL to an empty object, which means every version unknown.
    provided_versions: Mapped[dict[str, list[str]] | None] = mapped_column(
        JSONB, nullable=True
    )
    dependencies: Mapped[list[dict[str, object]] | None] = mapped_column(
        JSONB, nullable=True
    )
    mc_versions: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # Where the content is needed: server / client / both. Auto-detected at ingest,
    # manually overridable; governs working-set presence. NOT NULL with a 'both' server
    # default.
    side: Mapped[str] = mapped_column(String, nullable=False, server_default="both")
    # {mod id: 'server' | 'client' | 'both'}: the side that the descriptor of each mod
    # in the jar names, whatever side is set to; {} when all are for both. NULL is not
    # known: a row written before the column, or another loader's jar.
    mod_sides: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # Required and incompatible Modrinth catalog dependencies, keyed by project_id:
    # [{"project_id", "required" | "incompatible", "slug", "title"}]. Captured at ingest
    # from the selected version's catalog deps; evaluated (by project_id) alongside the
    # manifest deps for Modrinth plugins. Nullable; the repository maps a NULL JSON
    # column to an empty list.
    catalog_dependencies: Mapped[list[dict[str, object]] | None] = mapped_column(
        JSONB, nullable=True
    )
    # The digest of the parser that read the manifest columns from the jar. NULL is not
    # known: a row written before it, or imported ones.
    manifest_parser: Mapped[str | None] = mapped_column(String, nullable=True)
    # {"row": {field: value} | null}: the row before a change whose file step is not
    # done yet, the fields that differ; null for an install. NULL when none is owed.
    previous: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
