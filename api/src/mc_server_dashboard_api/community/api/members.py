"""HTTP edge for community membership management (Section 6.3, 6.4).

Routes live under ``/communities/{community_id}/members`` per the established
convention so ``require_permission`` can read ``community_id`` from the path and
apply the two-layer check (non-member -> 404 with no existence signal,
member-without-permission -> 403; Section 6.4). The router is thin: it resolves
use cases via dependency injection, runs them, and serialises the result.

Permission gating per operation:

- add (``member:add``) / remove (``member:remove``) / list (``member:read``).
- a member's role change uses ``role:manage``: it changes what a member can *do*,
  so it is a role-management operation, not merely member-add.

Domain errors are translated to HTTP codes here.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field, model_validator

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.application.manage_membership import (
    AddMember,
    ListMembers,
    MemberView,
    RemoveMember,
    SetMemberRoles,
)
from mc_server_dashboard_api.community.domain.entities import Membership
from mc_server_dashboard_api.community.domain.errors import (
    CommunityNotFoundError,
    GatePermissionMissingError,
    LastOwnerRemovalError,
    MemberRolesChangedError,
    MembershipAlreadyExistsError,
    MembershipNotFoundError,
    MemberUserNotFoundError,
    PermissionCeilingExceededError,
    RoleNotFoundError,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    RoleId,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_add_member,
    get_audit_recorder,
    get_list_members,
    get_remove_member,
    get_set_member_roles,
    require_permission,
)
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute
from mc_server_dashboard_api.http_problem import ProblemException, problem

router = APIRouter(route_class=RequestBodyLimitRoute)


class AddMemberRequest(BaseModel):
    """Identify the user to add by *exactly one* of id or exact username.

    ``user_id`` is the original contract; ``username`` (issue #355) lets a
    community owner who lacks the platform-admin user listing name the account
    directly. Supplying both or neither is a 422 validation error, so the caller
    must choose one unambiguous identifier.
    """

    user_id: str | None = Field(default=None, min_length=1)
    # A lookup, so a DoS guard only (issue #3689): not the 64-character write
    # cap, so an account whose name was stored before it can still be named.
    username: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def _exactly_one_identifier(self) -> "AddMemberRequest":
        if (self.user_id is None) == (self.username is None):
            raise ValueError("provide exactly one of user_id or username")
        return self


class SetMemberRolesRequest(BaseModel):
    """The roles the member is to hold, and the ones the change started from.

    Both are whole sets: order and repeats mean nothing. ``expected_role_ids``
    are the roles the caller last read. When the member holds other roles by now,
    the change is refused (409 ``roles_changed``) rather than undo the change that
    made it so.
    """

    role_ids: list[str]
    expected_role_ids: list[str]


class MembershipResponse(BaseModel):
    """Public view of a membership (the (user, community) join, DATABASE.md 5)."""

    membership_id: str
    user_id: str

    @classmethod
    def from_entity(cls, membership: Membership) -> "MembershipResponse":
        return cls(
            membership_id=str(membership.id.value),
            user_id=str(membership.user_id.value),
        )


class MemberRoleResponse(BaseModel):
    """A role a member holds."""

    id: str
    name: str


class MemberResponse(BaseModel):
    """A member of a community with their username and the roles they hold.

    ``username`` is ``null`` only when the id does not resolve in the identity
    store — unreachable in normal operation given the ``ON DELETE CASCADE`` FK
    from ``membership`` to ``user`` (DATABASE.md Section 5); it is a defensive
    fallback so a UI client always receives the member row (issue #78).
    """

    membership_id: str
    user_id: str
    username: str | None
    roles: list[MemberRoleResponse]

    @classmethod
    def from_view(cls, view: MemberView) -> "MemberResponse":
        return cls(
            membership_id=str(view.membership_id.value),
            user_id=str(view.user_id.value),
            username=view.username,
            roles=[
                MemberRoleResponse(id=str(role.id.value), name=role.name.value)
                for role in view.roles
            ],
        )


@router.post(
    "/communities/{community_id}/members",
    status_code=status.HTTP_201_CREATED,
)
async def add_member(
    community_id: uuid.UUID,
    body: AddMemberRequest,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("member:add")))
    ],
    use_case: Annotated[AddMember, Depends(get_add_member)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> MembershipResponse:
    try:
        membership = await use_case(
            community_id=CommunityId(community_id),
            user_id=_parse_user_id(body.user_id) if body.user_id is not None else None,
            username=body.username,
        )
    except MemberUserNotFoundError as exc:
        raise problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "user_not_found") from exc
    except MembershipAlreadyExistsError as exc:
        raise problem(status.HTTP_409_CONFLICT, "already_member") from exc
    except CommunityNotFoundError as exc:
        raise _not_found() from exc
    await recorder.record(
        AuditEvent(
            operation=ops.MEMBER_ADD,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_USER,
            target_id=membership.user_id.value,
        )
    )
    return MembershipResponse.from_entity(membership)


@router.get("/communities/{community_id}/members")
async def list_members(
    community_id: uuid.UUID,
    _authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("member:read")))
    ],
    use_case: Annotated[ListMembers, Depends(get_list_members)],
) -> list[MemberResponse]:
    try:
        members = await use_case(community_id=CommunityId(community_id))
    except CommunityNotFoundError as exc:
        raise _not_found() from exc
    return [MemberResponse.from_view(view) for view in members]


@router.delete(
    "/communities/{community_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_member(
    community_id: uuid.UUID,
    user_id: uuid.UUID,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("member:remove")))
    ],
    use_case: Annotated[RemoveMember, Depends(get_remove_member)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    try:
        await use_case(community_id=CommunityId(community_id), user_id=UserId(user_id))
    except MembershipNotFoundError as exc:
        raise _not_found() from exc
    except CommunityNotFoundError as exc:
        raise _not_found() from exc
    except LastOwnerRemovalError as exc:
        raise problem(status.HTTP_409_CONFLICT, "last_owner") from exc
    await recorder.record(
        AuditEvent(
            operation=ops.MEMBER_REMOVE,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_USER,
            target_id=user_id,
        )
    )


@router.put(
    "/communities/{community_id}/members/{user_id}/roles",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def set_member_roles(
    community_id: uuid.UUID,
    user_id: uuid.UUID,
    body: SetMemberRolesRequest,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("role:manage")))
    ],
    use_case: Annotated[SetMemberRoles, Depends(get_set_member_roles)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    try:
        change = await use_case(
            community_id=CommunityId(community_id),
            user_id=UserId(user_id),
            role_ids=_parse_role_ids(body.role_ids),
            expected_role_ids=_parse_role_ids(body.expected_role_ids),
            actor_id=authorized.user_id,
        )
    except MembershipNotFoundError as exc:
        raise _not_found() from exc
    except RoleNotFoundError as exc:
        raise _not_found() from exc
    except CommunityNotFoundError as exc:
        raise _not_found() from exc
    except MemberRolesChangedError as exc:
        raise problem(status.HTTP_409_CONFLICT, "roles_changed") from exc
    except GatePermissionMissingError as exc:
        raise _gate_forbidden(exc) from exc
    except PermissionCeilingExceededError as exc:
        raise _permission_ceiling(exc) from exc
    except LastOwnerRemovalError as exc:
        raise problem(status.HTTP_409_CONFLICT, "last_owner") from exc
    # One row per role assigned and per role unassigned.
    for operation in [ops.ROLE_ASSIGN] * len(change.assigned) + [
        ops.ROLE_UNASSIGN
    ] * len(change.unassigned):
        await recorder.record(
            AuditEvent(
                operation=operation,
                outcome=Outcome.SUCCESS,
                actor_id=authorized.user_id.value,
                community_id=community_id,
                target_type=ops.TARGET_USER,
                target_id=user_id,
            )
        )


def _parse_user_id(raw: str) -> UserId:
    try:
        return UserId(uuid.UUID(raw))
    except ValueError as exc:
        raise problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_user_id") from exc


def _parse_role_ids(raw: list[str]) -> set[RoleId]:
    try:
        return {RoleId(uuid.UUID(role_id)) for role_id in raw}
    except ValueError as exc:
        raise problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_role_id") from exc


def _permission_ceiling(exc: PermissionCeilingExceededError) -> ProblemException:
    return problem(
        status.HTTP_403_FORBIDDEN,
        "permission_ceiling",
        extensions={"permissions": exc.exceeded},
    )


def _gate_forbidden(exc: GatePermissionMissingError) -> ProblemException:
    # The gate was revoked after it admitted the caller (#3245): the gate's own
    # refusal, as it now answers.
    return problem(
        status.HTTP_403_FORBIDDEN,
        "forbidden",
        extensions={"permission": exc.permission},
    )


def _not_found() -> ProblemException:
    # Keep the no-existence-signal posture (Section 6.4): a missing member, a role
    # outside this community, or a community that vanished concurrently all 404.
    return problem(status.HTTP_404_NOT_FOUND, "not_found")
