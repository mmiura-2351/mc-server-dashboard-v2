"""HTTP edge for community role management (REQUIREMENTS.md Section 6.4).

Routes live under ``/communities/{community_id}/roles`` so ``require_permission``
can read ``community_id`` from the path and apply the two-layer check (non-member
-> 404 with no existence signal, member-without-permission -> 403).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field, model_validator

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.application.manage_role import (
    CreateRole,
    DeleteRole,
    ListRoles,
    ReadRole,
    UpdateRole,
)
from mc_server_dashboard_api.community.domain.entities import Role
from mc_server_dashboard_api.community.domain.errors import (
    CommunityNotFoundError,
    GatePermissionMissingError,
    InvalidPermissionError,
    InvalidRoleNameError,
    PermissionCeilingExceededError,
    PresetRoleNotEditableError,
    RoleAlreadyExistsError,
    RoleNotFoundError,
    RolePermissionsChangedError,
    UnknownPermissionError,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    RoleId,
)
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_create_role,
    get_delete_role,
    get_list_roles,
    get_read_role,
    get_update_role,
    require_permission,
)
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute
from mc_server_dashboard_api.http_problem import ProblemException, problem

router = APIRouter(route_class=RequestBodyLimitRoute)


class CreateRoleRequest(BaseModel):
    name: str = Field(min_length=1)
    permissions: list[str]


class UpdateRoleRequest(BaseModel):
    """A new name, a new permission set, or both; what is left out is kept.

    ``permissions`` replaces the whole set, so it needs ``expected_permissions``,
    the set the caller last read. When the role holds another set by now, the
    edit is refused (409 ``permissions_changed``) rather than undo the edit that
    made it so. One without the other is a 422 validation error.
    """

    name: str | None = Field(default=None, min_length=1)
    permissions: list[str] | None = None
    expected_permissions: list[str] | None = None

    @model_validator(mode="after")
    def _expected_with_permissions(self) -> "UpdateRoleRequest":
        if (self.permissions is None) != (self.expected_permissions is None):
            raise ValueError("provide permissions and expected_permissions together")
        return self


class RoleResponse(BaseModel):
    """Public view of a community role (DATABASE.md Section 5)."""

    id: str
    name: str
    permissions: list[str]
    is_preset: bool

    @classmethod
    def from_entity(cls, role: Role) -> "RoleResponse":
        return cls(
            id=str(role.id.value),
            name=role.name.value,
            permissions=sorted(perm.value for perm in role.permissions),
            is_preset=role.is_preset,
        )


@router.get("/communities/{community_id}/roles")
async def list_roles(
    community_id: uuid.UUID,
    _authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("role:read")))
    ],
    use_case: Annotated[ListRoles, Depends(get_list_roles)],
) -> list[RoleResponse]:
    roles = await use_case(community_id=CommunityId(community_id))
    return [RoleResponse.from_entity(role) for role in roles]


@router.get("/communities/{community_id}/roles/{role_id}")
async def read_role(
    community_id: uuid.UUID,
    role_id: uuid.UUID,
    _authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("role:read")))
    ],
    use_case: Annotated[ReadRole, Depends(get_read_role)],
) -> RoleResponse:
    try:
        role = await use_case(
            community_id=CommunityId(community_id), role_id=RoleId(role_id)
        )
    except RoleNotFoundError as exc:
        raise _not_found() from exc
    return RoleResponse.from_entity(role)


@router.post(
    "/communities/{community_id}/roles",
    status_code=status.HTTP_201_CREATED,
)
async def create_role(
    community_id: uuid.UUID,
    body: CreateRoleRequest,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("role:manage")))
    ],
    use_case: Annotated[CreateRole, Depends(get_create_role)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> RoleResponse:
    try:
        role = await use_case(
            community_id=CommunityId(community_id),
            actor_id=authorized.user_id,
            name=body.name,
            permissions=_parse_permissions(body.permissions),
        )
    except RoleAlreadyExistsError as exc:
        raise problem(status.HTTP_409_CONFLICT, "name_taken") from exc
    except InvalidRoleNameError as exc:
        raise problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_name") from exc
    except UnknownPermissionError as exc:
        raise _invalid_permission() from exc
    except GatePermissionMissingError as exc:
        raise _gate_forbidden(exc) from exc
    except PermissionCeilingExceededError as exc:
        raise _permission_ceiling(exc) from exc
    except CommunityNotFoundError as exc:
        raise _not_found() from exc
    await recorder.record(
        AuditEvent(
            operation=ops.ROLE_CREATE,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_ROLE,
            target_id=role.id.value,
        )
    )
    return RoleResponse.from_entity(role)


@router.patch("/communities/{community_id}/roles/{role_id}")
async def update_role(
    community_id: uuid.UUID,
    role_id: uuid.UUID,
    body: UpdateRoleRequest,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("role:manage")))
    ],
    use_case: Annotated[UpdateRole, Depends(get_update_role)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> RoleResponse:
    try:
        role = await use_case(
            community_id=CommunityId(community_id),
            role_id=RoleId(role_id),
            actor_id=authorized.user_id,
            name=body.name,
            permissions=(
                None
                if body.permissions is None
                else _parse_permissions(body.permissions)
            ),
            expected_permissions=(
                None
                if body.expected_permissions is None
                else _parse_permissions(body.expected_permissions)
            ),
        )
    except RoleNotFoundError as exc:
        raise _not_found() from exc
    except CommunityNotFoundError as exc:
        raise _not_found() from exc
    except PresetRoleNotEditableError as exc:
        raise problem(status.HTTP_409_CONFLICT, "preset_role") from exc
    except RolePermissionsChangedError as exc:
        raise problem(status.HTTP_409_CONFLICT, "permissions_changed") from exc
    except RoleAlreadyExistsError as exc:
        raise problem(status.HTTP_409_CONFLICT, "name_taken") from exc
    except InvalidRoleNameError as exc:
        raise problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_name") from exc
    except UnknownPermissionError as exc:
        raise _invalid_permission() from exc
    except GatePermissionMissingError as exc:
        raise _gate_forbidden(exc) from exc
    except PermissionCeilingExceededError as exc:
        raise _permission_ceiling(exc) from exc
    await recorder.record(
        AuditEvent(
            operation=ops.ROLE_UPDATE,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_ROLE,
            target_id=role.id.value,
        )
    )
    return RoleResponse.from_entity(role)


@router.delete(
    "/communities/{community_id}/roles/{role_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_role(
    community_id: uuid.UUID,
    role_id: uuid.UUID,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("role:manage")))
    ],
    use_case: Annotated[DeleteRole, Depends(get_delete_role)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    try:
        await use_case(community_id=CommunityId(community_id), role_id=RoleId(role_id))
    except RoleNotFoundError as exc:
        raise _not_found() from exc
    except PresetRoleNotEditableError as exc:
        raise problem(status.HTTP_409_CONFLICT, "preset_role") from exc
    await recorder.record(
        AuditEvent(
            operation=ops.ROLE_DELETE,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_ROLE,
            target_id=role_id,
        )
    )


def _parse_permissions(raw: list[str]) -> set[Permission]:
    # Shape (<resource>:<action>) only; catalog validation is the use case's job,
    # surfacing as UnknownPermissionError.
    try:
        return {Permission(code) for code in raw}
    except InvalidPermissionError as exc:
        raise _invalid_permission() from exc


def _invalid_permission() -> ProblemException:
    return problem(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_permission")


def _permission_ceiling(exc: PermissionCeilingExceededError) -> ProblemException:
    return problem(
        status.HTTP_403_FORBIDDEN,
        "permission_ceiling",
        extensions={"permissions": exc.exceeded},
    )


def _gate_forbidden(exc: GatePermissionMissingError) -> ProblemException:
    # The gate was revoked after it admitted the caller: the gate's own
    # refusal, as it now answers.
    return problem(
        status.HTTP_403_FORBIDDEN,
        "forbidden",
        extensions={"permission": exc.permission},
    )


def _not_found() -> ProblemException:
    # Keep the no-existence-signal posture (REQUIREMENTS.md Section 6.4): a role
    # outside this community or a community that vanished concurrently both 404.
    return problem(status.HTTP_404_NOT_FOUND, "not_found")
