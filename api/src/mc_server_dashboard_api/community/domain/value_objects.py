"""Value objects for the community context: ids, names, and permission codes.

Pure and immutable. Ids wrap a UUID (the application-generated primary key,
DATABASE.md Section 2). ``CommunityName`` / ``RoleName`` enforce the invariants
the schema relies on, and ``Permission`` enforces the ``<resource>:<action>``
shape (REQUIREMENTS.md Appendix A) — validation against the authoritative catalog
is ``permissions.py``'s.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from mc_server_dashboard_api.community.domain.errors import (
    InvalidCommunityNameError,
    InvalidPermissionError,
    InvalidRoleNameError,
)
from mc_server_dashboard_api.name_characters import (
    MAX_NAME_LENGTH,
    has_visible_character,
    is_refused_name_character,
)


@dataclass(frozen=True)
class CommunityId:
    """The identity of a :class:`~.entities.Community` (a UUID primary key)."""

    value: uuid.UUID

    @classmethod
    def new(cls) -> CommunityId:
        """Generate a fresh, random community id."""

        return cls(uuid.uuid4())


@dataclass(frozen=True)
class MembershipId:
    """The identity of a :class:`~.entities.Membership` (a UUID primary key)."""

    value: uuid.UUID

    @classmethod
    def new(cls) -> MembershipId:
        """Generate a fresh, random membership id."""

        return cls(uuid.uuid4())


@dataclass(frozen=True)
class RoleId:
    """The identity of a :class:`~.entities.Role` (a UUID primary key)."""

    value: uuid.UUID

    @classmethod
    def new(cls) -> RoleId:
        """Generate a fresh, random role id."""

        return cls(uuid.uuid4())


@dataclass(frozen=True)
class ResourceGrantId:
    """The identity of a :class:`~.entities.ResourceGrant` (a UUID primary key)."""

    value: uuid.UUID

    @classmethod
    def new(cls) -> ResourceGrantId:
        """Generate a fresh, random resource-grant id."""

        return cls(uuid.uuid4())


@dataclass(frozen=True)
class UserId:
    """A foreign reference to an identity-context user, by id value only.

    The community domain never imports the identity domain (DEVELOPMENT.md
    Section 5). The persistence-layer FK to ``user.id`` enforces referential
    integrity.
    """

    value: uuid.UUID


@dataclass(frozen=True)
class AuthUser:
    """The subject of an authorization decision, by id value and admin flag.

    The community domain never imports the identity ``User`` (see :class:`UserId`);
    the edge projects the authenticated user onto these two fields. ``user_id``
    drives the Layer-2 role/grant lookup; ``is_platform_admin`` is the separate
    platform-admin axis evaluated outside any Community (FR-AUTHZ-5).
    """

    user_id: UserId
    is_platform_admin: bool = False


@dataclass(frozen=True)
class ResourceRef:
    """The resource an operation targets, for ``can(user, operation, resource)``.

    Always names the ``community_id`` the operation happens in (the Layer-2
    scope). ``resource_type`` / ``resource_id`` identify a specific resource
    (e.g. a server) when the operation is per-resource — they are what a
    resource grant must match exactly (FR-AUTHZ-2); both ``None`` for a
    community-level operation. Platform-admin operations ignore this ref
    entirely (FR-AUTHZ-5).
    """

    community_id: CommunityId
    resource_type: str | None = None
    resource_id: uuid.UUID | None = None


@dataclass(frozen=True)
class CommunityName:
    """A community's display name.

    Surrounding whitespace is trimmed. A blank name is rejected, and so is one
    with no character outside the format characters (Unicode ``Cf``) and the
    spaces and separators (``Zs``, ``Zl``, ``Zp``), which shows as empty, and
    one that carries a character no name may carry: a control character, a line
    or paragraph separator, or a lone surrogate. So is one longer than
    :data:`~mc_server_dashboard_api.name_characters.MAX_NAME_LENGTH` characters
    once trimmed. The schema's
    ``UNIQUE(name)`` (DATABASE.md Section 5) handles uniqueness exactly.

    A name read back from a row is built with :meth:`stored` instead, which
    checks nothing, so a row stored before the rule keeps its name.
    """

    value: str

    def __init__(self, value: str) -> None:
        trimmed = value.strip()
        if not has_visible_character(trimmed):
            raise InvalidCommunityNameError("community name must not be blank")
        if len(trimmed) > MAX_NAME_LENGTH:
            raise InvalidCommunityNameError(
                f"community name must be at most {MAX_NAME_LENGTH} characters"
            )
        if any(is_refused_name_character(c) for c in trimmed):
            raise InvalidCommunityNameError(
                "community name must carry no control character, line separator "
                "or lone surrogate"
            )
        object.__setattr__(self, "value", trimmed)

    @classmethod
    def stored(cls, value: str) -> CommunityName:
        """The name a community row holds, exactly as it holds it."""

        name = object.__new__(cls)
        object.__setattr__(name, "value", value)
        return name


@dataclass(frozen=True)
class RoleName:
    """A role's name, unique within its community (DATABASE.md Section 5).

    Surrounding whitespace is trimmed. A blank name is rejected, and so is one
    that shows as empty, carries a character no name may carry or is too long,
    as :class:`CommunityName` says.

    A name read back from a row is built with :meth:`stored` instead, which
    checks nothing, so a row stored before the rule keeps its name.
    """

    value: str

    def __init__(self, value: str) -> None:
        trimmed = value.strip()
        if not has_visible_character(trimmed):
            raise InvalidRoleNameError("role name must not be blank")
        if len(trimmed) > MAX_NAME_LENGTH:
            raise InvalidRoleNameError(
                f"role name must be at most {MAX_NAME_LENGTH} characters"
            )
        if any(is_refused_name_character(c) for c in trimmed):
            raise InvalidRoleNameError(
                "role name must carry no control character, line separator "
                "or lone surrogate"
            )
        object.__setattr__(self, "value", trimmed)

    @classmethod
    def stored(cls, value: str) -> RoleName:
        """The name a role row holds, exactly as it holds it."""

        name = object.__new__(cls)
        object.__setattr__(name, "value", value)
        return name


@dataclass(frozen=True)
class Permission:
    """An operation permission code of the form ``<resource>:<action>``.

    Only the *shape* is validated here (a single ``:`` with non-empty resource
    and action and no surrounding whitespace). Whether the code is in the
    authoritative catalog (REQUIREMENTS.md Appendix A) is checked by the functions
    of ``permissions.py``.
    """

    value: str

    def __init__(self, value: str) -> None:
        resource, sep, action = value.partition(":")
        if not sep or not resource or not action or ":" in action:
            raise InvalidPermissionError(
                "permission must be of the form <resource>:<action>"
            )
        if value != value.strip():
            raise InvalidPermissionError(
                "permission must not have surrounding whitespace"
            )
        object.__setattr__(self, "value", value)
