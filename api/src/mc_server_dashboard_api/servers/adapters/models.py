"""SQLAlchemy ORM model for the ``server`` table (DATABASE.md Section 7).

Maps the ``server`` table. An adapter detail: the domain entity
(:class:`~mc_server_dashboard_api.servers.domain.entities.Server`) is
framework-free and is translated to/from this model in the repository. The
``community_id`` column FKs the community ``community`` table at the persistence
layer (``ON DELETE RESTRICT``: a community is not deleted while it holds a
server, issue #3218); ``assigned_worker_id`` is a plain nullable UUID —
the ``worker`` table is not yet a persisted relation (the fleet registry is
in-memory), so DATABASE.md's ``ON DELETE SET NULL`` FK to ``worker.id`` lands
when that table does. The CHECK constraints mirror DATABASE.md's enum columns.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import false

from mc_server_dashboard_api.core.adapters.database import Base

_SERVER_TYPES = ("vanilla", "paper", "fabric", "forge", "neoforge")
_DESIRED_STATES = ("running", "stopped")
_OBSERVED_STATES = (
    "starting",
    "running",
    "stopping",
    "stopped",
    "restarting",
    "crashed",
    "unknown",
)
_CRASH_REASONS = (
    "forge_install_failed",
    "forge_install_out_of_memory",
    "forge_install_java_incompatible",
    "java_incompatible",
    "out_of_memory",
)
_FINAL_SNAPSHOT_REFUSALS = ("busy", "unavailable")
_WORKING_SET_CONDITIONS = ("working_set_incomplete", "working_set_corrupt")


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ServerModel(Base):
    """Row of the ``server`` table (DATABASE.md Section 7)."""

    __tablename__ = "server"
    __table_args__ = (
        # A server name is unique within its community (DATABASE.md Section 7).
        UniqueConstraint("community_id", "name", name="uq_server_community_name"),
        # Redundant with the primary key as a uniqueness rule; it is the target
        # of ``resource_grant``'s server FK, which pins a grant's community to
        # its server's.
        UniqueConstraint("id", "community_id", name="uq_server_id_community"),
        # The tracked game port is unique deployment-wide (issue #243); NULLs are
        # allowed (legacy/imported rows carry none) and never collide under Postgres.
        UniqueConstraint("game_port", name="uq_server_game_port"),
        # The public Bedrock UDP port is unique deployment-wide (issue #1541);
        # NULL (no Geyser detected) never collides under Postgres.
        UniqueConstraint("bedrock_port", name="uq_server_bedrock_port"),
        # The relay slug is unique deployment-wide (issue #955): a DNS label that
        # becomes the hostname prefix ``<slug>.<base_domain>`` on the relay path.
        UniqueConstraint("slug", name="uq_server_slug"),
        CheckConstraint(
            _in_clause("server_type", _SERVER_TYPES), name="ck_server_type"
        ),
        CheckConstraint(
            _in_clause("desired_state", _DESIRED_STATES),
            name="ck_server_desired_state",
        ),
        CheckConstraint(
            _in_clause("observed_state", _OBSERVED_STATES),
            name="ck_server_observed_state",
        ),
        CheckConstraint(
            _in_clause("crash_reason", _CRASH_REASONS),
            name="ck_server_crash_reason",
        ),
        CheckConstraint(
            _in_clause("final_snapshot_refusal", _FINAL_SNAPSHOT_REFUSALS),
            name="ck_server_final_snapshot_refusal",
        ),
        CheckConstraint(
            _in_clause("working_set_condition", _WORKING_SET_CONDITIONS),
            name="ck_server_working_set_condition",
        ),
        # Index on (assigned_worker_id) for "all servers on Worker X" (FR-WRK-4).
        Index("ix_server_assigned_worker_id", "assigned_worker_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    community_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("community.id", ondelete="RESTRICT"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    mc_edition: Mapped[str] = mapped_column(String, nullable=False)
    mc_version: Mapped[str] = mapped_column(String, nullable=False)
    server_type: Mapped[str] = mapped_column(String, nullable=False)
    config: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    # The Minecraft game port (issue #243), assigned at create from the configured
    # range and unique deployment-wide. Nullable: legacy/imported rows carry none.
    game_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The public Bedrock UDP port (issue #1541), allocated from the dedicated UDP
    # window when Geyser is detected among the server's plugins and released on
    # Geyser uninstall or on a backup restore that leaves no Geyser (issue
    # #4823). Nullable: NULL is the not-Bedrock-enabled state.
    bedrock_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    desired_state: Mapped[str] = mapped_column(String, nullable=False)
    observed_state: Mapped[str] = mapped_column(String, nullable=False)
    observed_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # No FK: the worker table is not yet persisted (DATABASE.md Section 7 note).
    assigned_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # The Worker a platform admin pinned the server to (issue #4096), or NULL
    # for automatic placement. No FK, as ``assigned_worker_id``.
    pinned_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # The relay slug (issue #955): a DNS-label string unique deployment-wide,
    # auto-generated at create and renameable. NOT NULL; the migration backfills
    # existing rows.
    slug: Mapped[str] = mapped_column(String, nullable=False)
    # The scheduled-backup retention policy (issue #1841): ``{"keep_last": N}``
    # or ``{"daily": D, "weekly": W, "monthly": M}``. Nullable: a SQL NULL or a
    # JSON null means no retention is configured (scheduled backups accumulate
    # unbounded). The API writes the JSON null: the column binds None as JSON
    # null (#4168).
    backup_retention: Mapped[dict[str, object] | None] = mapped_column(
        JSONB, nullable=True
    )
    # The last crash's reason and detail (issue #3281), written with the
    # observed state: set by the write that records ``crashed``, NULL after any
    # other. The reason is NULL for an unclassified crash; the detail is the
    # Worker's text, bounded before the write.
    crash_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    crash_detail: Mapped[str | None] = mapped_column(String, nullable=True)
    # Whether the assigned Worker has yet to hydrate the server (issue #3890):
    # set by the placement of a start, cleared once that Worker holds the
    # store's working set, reports the server running, or is released. While
    # set, nothing publishes a snapshot from that Worker.
    awaiting_hydrate: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    # Why the assigned Worker refused the stop's final snapshot (issue #4054):
    # ``busy`` / ``unavailable``, written only while the stopped row is still
    # assigned to that Worker, and cleared with the assignment. NULL otherwise.
    final_snapshot_refusal: Mapped[str | None] = mapped_column(String, nullable=True)
    # How the final snapshot of the last stop failed and the Worker it was owed
    # from (issue #3977): written together, with the release made without it, and
    # cleared by the next published snapshot or the next ``running``. NULL
    # otherwise. No CHECK on the reason: it is the control plane's status, and a
    # refused value would fail the release. No FK, as ``assigned_worker_id``.
    final_snapshot_failure: Mapped[str | None] = mapped_column(String, nullable=True)
    final_snapshot_failed_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # Why the server's last snapshot was refused for its working set (issue
    # #900): one of the data plane's 422 working-set reasons, written by the
    # refused publish, or by the Worker's refusal over corrupt region files, and
    # cleared by the next publish that commits. NULL otherwise.
    working_set_condition: Mapped[str | None] = mapped_column(String, nullable=True)
    # What that refusal named of an incomplete set: ``{affected_count,
    # directories: [{directory, missing}], truncated}``, bounded by the data
    # plane's caps; NULL otherwise, a corrupt set's refusal included.
    # ``none_as_null`` so that a cleared condition is a SQL NULL, not a JSON
    # null.
    working_set_missing_regions: Mapped[dict[str, object] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # Whether the server's creation has yet to finish (issue #4065): set by the
    # insert, cleared once the last write of the working set has returned. A
    # start refuses the row while it is set.
    creation_incomplete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    # Whether a delete of the server got past its working-set prune and the row
    # stayed (issue #4813): set before the prune removes anything, never cleared.
    # Writes to the working set, a start and an export refuse the row.
    deletion_incomplete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    # The Worker that holds the server's working set known to be torn (issue
    # #3204), or NULL. Set by that Worker's report or refusal, cleared only by a
    # platform admin. While it is set, no start of the server is sent. No FK, as
    # ``assigned_worker_id``.
    working_set_torn_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
