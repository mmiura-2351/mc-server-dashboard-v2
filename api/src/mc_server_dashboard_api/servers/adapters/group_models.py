"""SQLAlchemy ORM models for player groups (DATABASE.md Section 7).

Five tables, normalized to match the existing relational model (DATABASE.md
Section 2):

- ``player_group`` — the community-scoped group of one ``kind`` (op / whitelist),
  ``UNIQUE(community_id, kind, name)`` and a ``kind`` CHECK enum.
- ``group_player`` — a player row under a group, ``UNIQUE(group_id, player_uuid)``
  (the upsert key); deleted with its group (``ON DELETE CASCADE``).
- ``server_group`` — the many-to-many attachment join (group <-> server), a
  composite PK; rows cascade when either side is deleted.
- ``server_group_sync_pending`` — one row per ``(server, kind)`` whose file is owed a
  regeneration at the server's next start; deleted with its server.
- ``server_group_sync_unpublished`` — one row per ``(server, kind)`` whose file a
  launch wrote into a Worker's working set and no snapshot has published yet;
  deleted with its server.

The framework-free domain entity is translated to/from these models in the
repository. The ``community_id`` / ``server_id`` FKs cascade so deleting a
community or a server tidies its groups/attachments automatically.
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from mc_server_dashboard_api.core.adapters.database import Base

_GROUP_KINDS = ("op", "whitelist")


class PlayerGroupModel(Base):
    """Row of the ``player_group`` table (DATABASE.md Section 7)."""

    __tablename__ = "player_group"
    __table_args__ = (
        UniqueConstraint(
            "community_id", "kind", "name", name="uq_player_group_community_kind_name"
        ),
        CheckConstraint(
            f"kind IN ({', '.join(repr(v) for v in _GROUP_KINDS)})",
            name="ck_player_group_kind",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    community_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("community.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)


class GroupPlayerModel(Base):
    """Row of the ``group_player`` table (a player under a group)."""

    __tablename__ = "group_player"
    __table_args__ = (
        UniqueConstraint("group_id", "player_uuid", name="uq_group_player_group_uuid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("player_group.id", ondelete="CASCADE"),
        nullable=False,
    )
    player_uuid: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    username: Mapped[str] = mapped_column(String, nullable=False)


class ServerGroupModel(Base):
    """Row of the ``server_group`` attachment join."""

    __tablename__ = "server_group"
    __table_args__ = (Index("ix_server_group_server_id", "server_id"),)

    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("player_group.id", ondelete="CASCADE"),
        primary_key=True,
    )
    server_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("server.id", ondelete="CASCADE"),
        primary_key=True,
    )


class ServerGroupSyncPendingModel(Base):
    """Row of ``server_group_sync_pending``: a file owed a regeneration."""

    __tablename__ = "server_group_sync_pending"
    __table_args__ = (
        CheckConstraint(
            f"kind IN ({', '.join(repr(v) for v in _GROUP_KINDS)})",
            name="ck_server_group_sync_pending_kind",
        ),
    )

    server_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("server.id", ondelete="CASCADE"),
        primary_key=True,
    )
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # The Worker a hydrated launch that carried this mark went to, whose answer
    # never came. No FK, as ``server.assigned_worker_id``.
    sent_to_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )


class ServerGroupSyncUnpublishedModel(Base):
    """Row of ``server_group_sync_unpublished``: a file only a Worker's set holds."""

    __tablename__ = "server_group_sync_unpublished"
    __table_args__ = (
        CheckConstraint(
            f"kind IN ({', '.join(repr(v) for v in _GROUP_KINDS)})",
            name="ck_server_group_sync_unpublished_kind",
        ),
    )

    server_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("server.id", ondelete="CASCADE"),
        primary_key=True,
    )
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # No FK, as ``server.assigned_worker_id``.
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # The store generation read once the launch that named ``worker_id`` succeeded.
    generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # As on ``server_group_sync_pending``.
    sent_to_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
