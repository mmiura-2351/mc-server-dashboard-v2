"""SQLAlchemy ORM models for the community tables (DATABASE.md Sections 5-6).

These map the ``community``, ``membership``, ``role``, ``membership_role`` and
``resource_grant`` tables. They are an adapter detail: the domain entities
(``domain.entities``) are framework-free, and these models are translated
to/from them in the repositories. The ``user_id`` columns FK the identity
``user`` table at the persistence layer (DATABASE.md Section 5); the domain side
holds only the id value.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from mc_server_dashboard_api.core.adapters.database import Base


class CommunityModel(Base):
    """Row of the ``community`` table (DATABASE.md Section 5)."""

    __tablename__ = "community"
    __table_args__ = (UniqueConstraint("name", name="uq_community_name"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    max_servers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_members: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class MembershipModel(Base):
    """Row of the ``membership`` table (DATABASE.md Section 5)."""

    __tablename__ = "membership"
    __table_args__ = (
        # A user is a member of a community at most once (DATABASE.md Section 5).
        UniqueConstraint(
            "user_id", "community_id", name="uq_membership_user_community"
        ),
        # The target of ``resource_grant``'s membership FK, which pins the grant's
        # denormalized ``(user_id, community_id)`` to the membership it names.
        UniqueConstraint(
            "id", "user_id", "community_id", name="uq_membership_id_user_community"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    community_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("community.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class RoleModel(Base):
    """Row of the ``role`` table: a community-scoped permission set (DATABASE.md 5)."""

    __tablename__ = "role"
    __table_args__ = (
        # Names are unique per community, not globally (DATABASE.md Section 5).
        UniqueConstraint("community_id", "name", name="uq_role_community_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    community_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("community.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    permissions: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)
    is_preset: Mapped[bool] = mapped_column(nullable=False, server_default=false())
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class MembershipRoleModel(Base):
    """Row of the ``membership_role`` join: roles assigned to a membership (5)."""

    __tablename__ = "membership_role"

    membership_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("membership.id", ondelete="CASCADE"),
        primary_key=True,
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("role.id", ondelete="CASCADE"),
        primary_key=True,
    )


class ResourceGrantModel(Base):
    """Row of the ``resource_grant`` table: a per-resource grant (DATABASE.md 6).

    Both parents are enforced foreign keys, ``ON DELETE CASCADE``, so a grant can
    neither be inserted for a membership or server that is gone nor outlive one
    deleted concurrently (issue #3216): ``(membership_id, user_id, community_id)``
    references the membership *instance* (a re-added member is a new row, so a
    grant validated against the removed one cannot attach to it), and
    ``(resource_id, community_id)`` references the server *in that community*,
    so a grant never names a server of another community. ``server`` is the
    only ``resource_type`` the CHECK admits.
    """

    __tablename__ = "resource_grant"
    __table_args__ = (
        # One grant row per member per resource (DATABASE.md Section 6).
        UniqueConstraint(
            "user_id",
            "resource_type",
            "resource_id",
            name="uq_resource_grant_user_resource",
        ),
        # ``resource_type`` is a CHECK-constrained enum; ``server`` in M1.
        CheckConstraint(
            "resource_type IN ('server')", name="ck_resource_grant_resource_type"
        ),
        # A grant belongs to the membership it was made under: removing the member
        # removes it (FR-MEM-3), and none can be created for a removed one.
        ForeignKeyConstraint(
            ["membership_id", "user_id", "community_id"],
            ["membership.id", "membership.user_id", "membership.community_id"],
            ondelete="CASCADE",
        ),
        # A grant names a server of its own community. ``server`` is the only
        # resource type (the CHECK above); a second type replaces this FK with
        # one per type.
        ForeignKeyConstraint(
            ["resource_id", "community_id"],
            ["server.id", "server.community_id"],
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    membership_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    community_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    resource_type: Mapped[str] = mapped_column(String, nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    permissions: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
