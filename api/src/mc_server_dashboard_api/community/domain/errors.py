"""Domain errors for the community context.

Raised by the domain, the use cases and the persistence adapters. They carry no
framework type and are translated to transport errors at the edge.
"""

from __future__ import annotations


class CommunityError(Exception):
    """Base class for community-domain invariant violations."""


class InvalidCommunityNameError(CommunityError):
    """A community name failed its validation rules (e.g. blank)."""


class InvalidRoleNameError(CommunityError):
    """A role name failed its validation rules (e.g. blank)."""


class InvalidPermissionError(CommunityError):
    """A permission code is not a well-formed ``<resource>:<action>`` string.

    This is the lightweight shape check only; the authoritative catalog
    (REQUIREMENTS.md Appendix A) is checked separately by
    :func:`~mc_server_dashboard_api.community.domain.permissions.require_known_permission`.
    """


class UnknownPermissionError(CommunityError):
    """A shape-valid permission code is absent from the authoritative catalog.

    Also raised for a catalogued code a role or a grant may not carry.
    """


class CommunityAlreadyExistsError(CommunityError):
    """A creation or a rename hit the community name uniqueness constraint."""


class RoleAlreadyExistsError(CommunityError):
    """A creation or a rename hit the per-community role name constraint."""


class MembershipAlreadyExistsError(CommunityError):
    """A user is already a member of the community (the ``UNIQUE`` pair)."""


class ResourceGrantAlreadyExistsError(CommunityError):
    """A grant already exists for the ``(user, resource_type, resource_id)`` triple."""


class OwnerUserNotFoundError(CommunityError):
    """The initial owner named for a community provisioning is not a known user.

    An unknown user id, or one whose account a concurrent deletion removed first.
    """


class MemberUserNotFoundError(CommunityError):
    """The user named for a manual member-add is not a known user.

    An unknown user id or username, or an account a concurrent deletion removed
    first.
    """


class CommunityNotFoundError(CommunityError):
    """The targeted community does not exist (read/update/delete on a missing id).

    Also raised by a write in a community deleted after the route's gate admitted
    the caller: a member add whose INSERT fails its foreign key onto
    ``community``, or a write that finds the community gone when it holds it
    against the deletion.
    """


class CommunityHasServersError(CommunityError):
    """The community cannot be deleted while it still holds a server.

    A community deletion only removes database rows: it cannot stop a server or
    apply the storage retention a server deletion performs. Its servers are
    therefore deleted first, one by one, through the server deletion.
    """


class MembershipNotFoundError(CommunityError):
    """The targeted user is not a member of the community.

    Raised by remove-member / a member's role change when the named user has no
    membership in the community.
    """


class MemberRolesChangedError(CommunityError):
    """A member's roles are no longer the ones the caller's change started from.

    A role change replaces the member's whole set, so one made from a set that
    another change has replaced since would undo that change unseen. It is
    refused, and nothing is written.
    """


class RoleNotFoundError(CommunityError):
    """The targeted role does not exist in the community.

    Also raised for a role that belongs to a *different* community (FR-AUTHZ-4),
    so nothing signals another community's roles.
    """


class RolePermissionsChangedError(CommunityError):
    """A role's permissions are no longer the ones the caller's edit started from.

    An edit replaces the role's whole set, so one made from a set that another
    edit has replaced since would undo that edit unseen, and give back a
    permission it removed. It is refused, and nothing is written.
    """


class PresetRoleNotEditableError(CommunityError):
    """An attempt was made to edit or delete a seeded preset role.

    The preset Owner role (FR-COMM-4) is what keeps a community administrable: it
    must always exist and grant the full community-scoped catalog, so preset
    roles are immutable and undeletable.
    """


class InvalidGrantResourceTypeError(CommunityError):
    """A resource grant named a ``resource_type`` no grant supports.

    ``server`` is the only one. A value outside it is rejected in the use case
    rather than tripping the database CHECK (DATABASE.md Section 6).
    """


class GrantTargetNotMemberError(CommunityError):
    """The user a grant targets is not a member of the community.

    A resource grant attaches permissions to a *member* (FR-AUTHZ-2). Granting to a
    non-member raises this rather than creating a grant that no membership backs.
    """


class GrantResourceNotFoundError(CommunityError):
    """The resource a grant targets does not exist in the community.

    A ``resource_id`` that names no resource in the community (a fabricated id, or
    one from another community). Reported as not-found at the edge, so nothing
    signals a resource outside the community.
    """


class ResourceGrantNotFoundError(CommunityError):
    """The targeted resource grant does not exist in the community.

    Also raised for a grant that belongs to a *different* community, so nothing
    signals another community's grants.
    """


class PermissionCeilingExceededError(CommunityError):
    """The actor tried to confer permissions they do not themselves hold.

    Every permission conferred through a role or grant must already be held by
    the actor. ``exceeded`` lists the sorted codes the actor lacks.
    """

    def __init__(self, exceeded: list[str]) -> None:
        self.exceeded = exceeded
        super().__init__(", ".join(exceeded))


class GatePermissionMissingError(CommunityError):
    """The actor no longer holds the permission that gates a conferral.

    The route admits a role or grant conferral on ``role:manage`` or
    ``grant:manage``; the conferral checks it again under the ceiling's locks,
    so a revocation that committed in between refuses the conferral.
    ``permission`` is the gate's code.
    """

    def __init__(self, permission: str) -> None:
        self.permission = permission
        super().__init__(permission)


class LastOwnerRemovalError(CommunityError):
    """The change would leave the community with no Owner-role holder.

    The preset Owner role (FR-COMM-4) is what keeps a community administrable.
    Raised by a member removal, or a role change, that would take it from its only
    holder.
    """
