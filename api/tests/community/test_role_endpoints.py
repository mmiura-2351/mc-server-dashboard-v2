"""Endpoint tests for the role router (REQUIREMENTS.md Section 6.4).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies the
two-layer gate and the domain-error -> HTTP-code mapping.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.community.application.manage_role import (
    CreateRole,
    UpdateRole,
)
from mc_server_dashboard_api.community.domain.clock import Clock
from mc_server_dashboard_api.community.domain.entities import Community, Role
from mc_server_dashboard_api.community.domain.errors import (
    CommunityNotFoundError,
    GatePermissionMissingError,
    PermissionCeilingExceededError,
    PresetRoleNotEditableError,
    RoleAlreadyExistsError,
    RoleNotFoundError,
    RolePermissionsChangedError,
    UnknownPermissionError,
)
from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    CommunityName,
    Permission,
    ResourceRef,
    RoleId,
    RoleName,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_create_role,
    get_current_user,
    get_delete_role,
    get_list_roles,
    get_membership_visibility,
    get_permission_checker,
    get_read_role,
    get_update_role,
)
from tests.client_utils import enter_client
from tests.community.fakes import FakeAuthzUnitOfWork
from tests.identity.fakes import make_user

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


class _FixedClock(Clock):
    def now(self) -> dt.datetime:
        return _NOW


class _FakeVisibility(MembershipVisibility):
    def __init__(self, *, member: bool) -> None:
        self._member = member

    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return self._member


class _FakeChecker(PermissionChecker):
    def __init__(self, *, allow: bool) -> None:
        self._allow = allow

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return self._allow


class _FakeUseCase:
    def __init__(self, *, result: object = None, error: Exception | None = None):
        self._result = result
        self._error = error
        self.calls: list[dict[str, object]] = []

    async def __call__(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _client(app: object) -> TestClient:
    return enter_client(TestClient(app))  # type: ignore[arg-type]


def _app(
    *,
    member: bool,
    allow: bool,
    list_uc: _FakeUseCase | None = None,
    read_uc: _FakeUseCase | None = None,
    create_uc: _FakeUseCase | None = None,
    update_uc: _FakeUseCase | None = None,
    delete_uc: _FakeUseCase | None = None,
) -> object:
    # Reuse the per-worker shared app; clear overrides on entry so a helper called
    # twice in one test starts clean.
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    if list_uc is not None:
        app.dependency_overrides[get_list_roles] = lambda: list_uc
    if read_uc is not None:
        app.dependency_overrides[get_read_role] = lambda: read_uc
    if create_uc is not None:
        app.dependency_overrides[get_create_role] = lambda: create_uc
    if update_uc is not None:
        app.dependency_overrides[get_update_role] = lambda: update_uc
    if delete_uc is not None:
        app.dependency_overrides[get_delete_role] = lambda: delete_uc
    return app


def _role(community: CommunityId, *, is_preset: bool = False) -> Role:
    return Role(
        id=RoleId.new(),
        community_id=community,
        name=RoleName("Editor"),
        permissions={Permission("server:read")},
        created_at=_NOW,
        updated_at=_NOW,
        is_preset=is_preset,
    )


def test_list_roles_authorized_returns_200() -> None:
    community = CommunityId.new()
    app = _app(member=True, allow=True, list_uc=_FakeUseCase(result=[_role(community)]))
    client = _client(app)
    resp = client.get(f"/api/communities/{community.value}/roles")
    assert resp.status_code == 200
    assert len(resp.json()) == 1


def test_list_roles_non_member_gets_404() -> None:
    app = _app(member=False, allow=True, list_uc=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/roles")
    assert resp.status_code == 404


def test_list_roles_without_permission_gets_403() -> None:
    app = _app(member=True, allow=False, list_uc=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/roles")
    assert resp.status_code == 403


def test_read_role_cross_community_gets_404() -> None:
    app = _app(
        member=True, allow=True, read_uc=_FakeUseCase(error=RoleNotFoundError("x"))
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_create_role_authorized_returns_201() -> None:
    community = CommunityId.new()
    app = _app(member=True, allow=True, create_uc=_FakeUseCase(result=_role(community)))
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community.value}/roles",
        json={"name": "Editor", "permissions": ["server:read"]},
    )
    assert resp.status_code == 201
    assert resp.json()["name"] == "Editor"


def test_create_role_without_permission_gets_403() -> None:
    app = _app(member=True, allow=False, create_uc=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/roles",
        json={"name": "Editor", "permissions": []},
    )
    assert resp.status_code == 403


def test_create_role_duplicate_name_returns_409() -> None:
    app = _app(
        member=True,
        allow=True,
        create_uc=_FakeUseCase(error=RoleAlreadyExistsError("x")),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/roles",
        json={"name": "Editor", "permissions": []},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "name_taken"


def test_create_role_unknown_permission_returns_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create_uc=_FakeUseCase(error=UnknownPermissionError("x")),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/roles",
        json={"name": "Editor", "permissions": ["server:read"]},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_permission"


def test_create_role_malformed_permission_returns_422() -> None:
    # Shape failure is caught at the edge before the use case runs.
    app = _app(member=True, allow=True, create_uc=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/roles",
        json={"name": "Editor", "permissions": ["not-a-permission"]},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_permission"


def test_create_role_ceiling_exceeded_returns_403() -> None:
    app = _app(
        member=True,
        allow=True,
        create_uc=_FakeUseCase(
            error=PermissionCeilingExceededError(["community:delete"])
        ),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/roles",
        json={"name": "Editor", "permissions": ["server:read"]},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "permission_ceiling"
    assert body["permissions"] == ["community:delete"]


def test_create_role_in_a_concurrently_deleted_community_gets_the_gate_404() -> None:
    # The community's deletion committed after the gate admitted the caller:
    # the answer is the one the gate now gives, a non-member's 404.
    url = f"/api/communities/{uuid.uuid4()}/roles"
    body = {"name": "Editor", "permissions": ["server:read"]}
    gate = _client(_app(member=False, allow=True, create_uc=_FakeUseCase())).post(
        url, json=body
    )
    app = _app(
        member=True,
        allow=True,
        create_uc=_FakeUseCase(error=CommunityNotFoundError("x")),
    )
    resp = _client(app).post(url, json=body)
    assert resp.status_code == 404
    assert resp.json() == gate.json()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        pytest.param("POST", "roles", id="create"),
        pytest.param("PATCH", f"roles/{uuid.uuid4()}", id="update"),
    ],
)
def test_conferral_whose_gate_was_revoked_meanwhile_gets_the_gate_403(
    method: str, path: str
) -> None:
    # role:manage was revoked after the gate admitted the caller: the
    # answer is the one the gate now gives.
    url = f"/api/communities/{uuid.uuid4()}/{path}"
    body: dict[str, object] = {"name": "Editor", "permissions": ["server:read"]}
    if method == "PATCH":
        body["expected_permissions"] = []
    gate = _client(
        _app(
            member=True, allow=False, create_uc=_FakeUseCase(), update_uc=_FakeUseCase()
        )
    ).request(method, url, json=body)
    refusing = _FakeUseCase(error=GatePermissionMissingError("role:manage"))
    app = _app(member=True, allow=True, create_uc=refusing, update_uc=refusing)
    resp = _client(app).request(method, url, json=body)
    assert resp.status_code == 403
    assert resp.json() == gate.json()


# A role's name follows the server-name rule: the route answers
# the use case's refusal with the existing reason.
_REFUSED_NAMES = [
    pytest.param("a\x1bb", id="esc"),
    pytest.param("a\u2028b", id="u+2028"),
    pytest.param("a\u2029b", id="u+2029"),
]


@pytest.mark.parametrize("name", _REFUSED_NAMES)
def test_create_role_refuses_a_name_the_rule_refuses(name: str) -> None:
    uow = FakeAuthzUnitOfWork()
    app = _app(member=True, allow=True)
    _shared_app.dependency_overrides[get_create_role] = lambda: CreateRole(
        uow=uow, clock=_FixedClock()
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/roles",
        json={"name": name, "permissions": ["server:read"]},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_name"
    assert uow.roles.by_id == {}


@pytest.mark.parametrize("name", _REFUSED_NAMES)
def test_update_role_refuses_a_name_the_rule_refuses(name: str) -> None:
    uow = FakeAuthzUnitOfWork()
    community = CommunityId.new()
    uow.communities.seed(
        Community(
            id=community, name=CommunityName("guild"), created_at=_NOW, updated_at=_NOW
        )
    )
    role = _role(community)
    uow.roles.by_id[role.id] = role
    app = _app(member=True, allow=True)
    _shared_app.dependency_overrides[get_update_role] = lambda: UpdateRole(
        uow=uow, clock=_FixedClock()
    )
    resp = _client(app).patch(
        f"/api/communities/{community.value}/roles/{role.id.value}",
        json={"name": name},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_name"
    assert uow.roles.by_id[role.id].name == RoleName("Editor")


def test_update_role_preset_returns_409() -> None:
    app = _app(
        member=True,
        allow=True,
        update_uc=_FakeUseCase(error=PresetRoleNotEditableError("x")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}",
        json={"name": "X"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "preset_role"


def test_update_role_from_an_obsolete_set_returns_409() -> None:
    update = _FakeUseCase(error=RolePermissionsChangedError("x"))
    app = _app(member=True, allow=True, update_uc=update)
    resp = _client(app).patch(
        f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}",
        json={"permissions": [], "expected_permissions": ["server:read"]},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "permissions_changed"
    assert update.calls[0]["expected_permissions"] == {Permission("server:read")}


@pytest.mark.parametrize("alone", ["permissions", "expected_permissions"])
def test_update_role_takes_a_set_only_with_the_set_expected(alone: str) -> None:
    update = _FakeUseCase()
    app = _app(member=True, allow=True, update_uc=update)
    resp = _client(app).patch(
        f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}",
        json={"name": "X", alone: ["server:read"]},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert update.calls == []


def test_update_role_duplicate_name_returns_409() -> None:
    app = _app(
        member=True,
        allow=True,
        update_uc=_FakeUseCase(error=RoleAlreadyExistsError("x")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}",
        json={"name": "Editor"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "name_taken"


def test_update_role_cross_community_gets_404() -> None:
    app = _app(
        member=True, allow=True, update_uc=_FakeUseCase(error=RoleNotFoundError("x"))
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}",
        json={"name": "X"},
    )
    assert resp.status_code == 404


def test_update_role_in_a_concurrently_deleted_community_gets_the_gate_404() -> None:
    url = f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}"
    body = {"permissions": ["server:read"], "expected_permissions": []}
    gate = _client(_app(member=False, allow=True, update_uc=_FakeUseCase())).patch(
        url, json=body
    )
    app = _app(
        member=True,
        allow=True,
        update_uc=_FakeUseCase(error=CommunityNotFoundError("x")),
    )
    resp = _client(app).patch(url, json=body)
    assert resp.status_code == 404
    assert resp.json() == gate.json()


def test_update_role_ceiling_exceeded_returns_403() -> None:
    app = _app(
        member=True,
        allow=True,
        update_uc=_FakeUseCase(error=PermissionCeilingExceededError(["server:delete"])),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}",
        json={"permissions": ["server:read"], "expected_permissions": []},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "permission_ceiling"
    assert body["permissions"] == ["server:delete"]


def test_delete_role_authorized_returns_204() -> None:
    app = _app(member=True, allow=True, delete_uc=_FakeUseCase())
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}")
    assert resp.status_code == 204


def test_delete_role_preset_returns_409() -> None:
    app = _app(
        member=True,
        allow=True,
        delete_uc=_FakeUseCase(error=PresetRoleNotEditableError("x")),
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}")
    assert resp.status_code == 409
    assert resp.json()["reason"] == "preset_role"


def test_delete_role_cross_community_gets_404() -> None:
    app = _app(
        member=True, allow=True, delete_uc=_FakeUseCase(error=RoleNotFoundError("x"))
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_delete_role_without_permission_gets_403() -> None:
    app = _app(member=True, allow=False, delete_uc=_FakeUseCase())
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/roles/{uuid.uuid4()}")
    assert resp.status_code == 403
