"""Endpoint tests for the membership routers (Section 6.3, 6.4).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies:

- every route applies the two-layer gate: non-member -> 404,
  member-without-permission -> 403, authorized member -> 2xx;
- domain errors map to the documented codes (unknown user 422, duplicate 409,
  last-Owner 409, missing member / cross-community role -> 404).
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.community.application.manage_membership import (
    MemberRolesChange,
    MemberView,
)
from mc_server_dashboard_api.community.domain.entities import Membership, Role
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
from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    MembershipId,
    Permission,
    ResourceRef,
    RoleId,
    RoleName,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_add_member,
    get_audit_recorder,
    get_current_user,
    get_list_members,
    get_membership_visibility,
    get_permission_checker,
    get_remove_member,
    get_set_member_roles,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.identity.fakes import make_user

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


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
    add_uc: _FakeUseCase | None = None,
    remove_uc: _FakeUseCase | None = None,
    list_uc: _FakeUseCase | None = None,
    roles_uc: _FakeUseCase | None = None,
) -> FastAPI:
    # Reuse the per-worker shared app; clear overrides on entry so a helper called
    # twice in one test starts clean (the shared_app wrapper clears between tests).
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    if add_uc is not None:
        app.dependency_overrides[get_add_member] = lambda: add_uc
    if remove_uc is not None:
        app.dependency_overrides[get_remove_member] = lambda: remove_uc
    if list_uc is not None:
        app.dependency_overrides[get_list_members] = lambda: list_uc
    if roles_uc is not None:
        app.dependency_overrides[get_set_member_roles] = lambda: roles_uc
    return app


def _membership(community_id: CommunityId, user_id: UserId) -> Membership:
    return Membership(
        id=MembershipId.new(),
        user_id=user_id,
        community_id=community_id,
        created_at=_NOW,
    )


# --- add member -------------------------------------------------------------


def test_add_member_authorized_returns_201() -> None:
    community = CommunityId.new()
    user = UserId(uuid.uuid4())
    use_case = _FakeUseCase(result=_membership(community, user))
    app = _app(member=True, allow=True, add_uc=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community.value}/members",
        json={"user_id": str(user.value)},
    )
    assert resp.status_code == 201
    assert resp.json()["user_id"] == str(user.value)


def test_add_member_non_member_gets_404() -> None:
    app = _app(member=False, allow=True, add_uc=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members", json={"user_id": str(uuid.uuid4())}
    )
    assert resp.status_code == 404


def test_add_member_without_permission_gets_403() -> None:
    app = _app(member=True, allow=False, add_uc=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members", json={"user_id": str(uuid.uuid4())}
    )
    assert resp.status_code == 403


def test_add_member_unknown_user_returns_422() -> None:
    app = _app(
        member=True, allow=True, add_uc=_FakeUseCase(error=MemberUserNotFoundError("x"))
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members", json={"user_id": str(uuid.uuid4())}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "user_not_found"


def test_add_member_duplicate_returns_409() -> None:
    app = _app(
        member=True,
        allow=True,
        add_uc=_FakeUseCase(error=MembershipAlreadyExistsError("x")),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members", json={"user_id": str(uuid.uuid4())}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "already_member"


def test_add_member_in_a_concurrently_deleted_community_gets_the_gate_404() -> None:
    # The community's deletion committed after the gate admitted the caller
    # (#2967): the answer is the one the gate now gives, a non-member's 404.
    url = f"/api/communities/{uuid.uuid4()}/members"
    body = {"user_id": str(uuid.uuid4())}
    gate = _client(_app(member=False, allow=True, add_uc=_FakeUseCase())).post(
        url, json=body
    )
    app = _app(
        member=True,
        allow=True,
        add_uc=_FakeUseCase(error=CommunityNotFoundError("x")),
    )
    resp = _client(app).post(url, json=body)
    assert resp.status_code == 404
    assert resp.json() == gate.json()


def test_add_member_invalid_user_id_returns_422() -> None:
    app = _app(member=True, allow=True, add_uc=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members", json={"user_id": "not-a-uuid"}
    )
    assert resp.status_code == 422


def test_add_member_by_username_passes_username_to_use_case() -> None:
    community = CommunityId.new()
    user = UserId(uuid.uuid4())
    use_case = _FakeUseCase(result=_membership(community, user))
    app = _app(member=True, allow=True, add_uc=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community.value}/members",
        json={"username": "alice"},
    )
    assert resp.status_code == 201
    assert use_case.calls[0]["username"] == "alice"
    assert use_case.calls[0]["user_id"] is None


def test_add_member_by_username_at_the_request_cap() -> None:
    # A lookup-only username: capped at 1024 as a DoS bound, not at the
    # 64-character write cap, so an account stored before it can be named
    # (issue #3689).
    community = CommunityId.new()
    use_case = _FakeUseCase(result=_membership(community, UserId(uuid.uuid4())))
    client = _client(_app(member=True, allow=True, add_uc=use_case))
    resp = client.post(
        f"/api/communities/{community.value}/members", json={"username": "a" * 1024}
    )
    assert resp.status_code == 201
    assert use_case.calls[0]["username"] == "a" * 1024


def test_add_member_by_username_past_the_request_cap_returns_422() -> None:
    use_case = _FakeUseCase()
    client = _client(_app(member=True, allow=True, add_uc=use_case))
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members", json={"username": "a" * 1025}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert use_case.calls == []


def test_add_member_unknown_username_returns_422_same_shape_as_unknown_id() -> None:
    # No-match on username is rejected exactly like an unknown user_id (issue #355).
    app = _app(
        member=True, allow=True, add_uc=_FakeUseCase(error=MemberUserNotFoundError("x"))
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members", json={"username": "ghost"}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "user_not_found"


def test_add_member_both_identifiers_returns_422() -> None:
    app = _app(member=True, allow=True, add_uc=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/members",
        json={"user_id": str(uuid.uuid4()), "username": "alice"},
    )
    assert resp.status_code == 422


def test_add_member_neither_identifier_returns_422() -> None:
    app = _app(member=True, allow=True, add_uc=_FakeUseCase())
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/members", json={})
    assert resp.status_code == 422


# --- list members -----------------------------------------------------------


def test_list_members_authorized_returns_200() -> None:
    community = CommunityId.new()
    user = UserId(uuid.uuid4())
    role = Role(
        id=RoleId.new(),
        community_id=community,
        name=RoleName("Owner"),
        permissions=set(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    view = MemberView(
        user_id=user,
        membership_id=MembershipId.new(),
        roles=[role],
        username="alice",
    )
    app = _app(member=True, allow=True, list_uc=_FakeUseCase(result=[view]))
    client = _client(app)
    resp = client.get(f"/api/communities/{community.value}/members")
    assert resp.status_code == 200
    assert resp.json()[0]["roles"] == [{"id": str(role.id.value), "name": "Owner"}]
    assert resp.json()[0]["user_id"] == str(user.value)
    assert resp.json()[0]["username"] == "alice"


def test_list_members_unresolved_username_is_null_in_response() -> None:
    # Defensive fallback: a member whose username does not resolve still appears,
    # with username null (issue #78).
    community = CommunityId.new()
    user = UserId(uuid.uuid4())
    view = MemberView(
        user_id=user,
        membership_id=MembershipId.new(),
        roles=[],
        username=None,
    )
    app = _app(member=True, allow=True, list_uc=_FakeUseCase(result=[view]))
    client = _client(app)
    resp = client.get(f"/api/communities/{community.value}/members")
    assert resp.status_code == 200
    assert resp.json()[0]["username"] is None


def test_list_members_non_member_gets_404() -> None:
    app = _app(member=False, allow=True, list_uc=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/members")
    assert resp.status_code == 404


def test_list_members_without_permission_gets_403() -> None:
    app = _app(member=True, allow=False, list_uc=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/members")
    assert resp.status_code == 403


# --- remove member ----------------------------------------------------------


def test_remove_member_authorized_returns_204() -> None:
    app = _app(member=True, allow=True, remove_uc=_FakeUseCase())
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/members/{uuid.uuid4()}")
    assert resp.status_code == 204


def test_remove_member_non_member_gets_404() -> None:
    app = _app(member=False, allow=True, remove_uc=_FakeUseCase())
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/members/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_remove_member_without_permission_gets_403() -> None:
    app = _app(member=True, allow=False, remove_uc=_FakeUseCase())
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/members/{uuid.uuid4()}")
    assert resp.status_code == 403


def test_remove_missing_member_returns_404() -> None:
    app = _app(
        member=True,
        allow=True,
        remove_uc=_FakeUseCase(error=MembershipNotFoundError("x")),
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/members/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_remove_last_owner_returns_409() -> None:
    app = _app(
        member=True,
        allow=True,
        remove_uc=_FakeUseCase(error=LastOwnerRemovalError("x")),
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/members/{uuid.uuid4()}")
    assert resp.status_code == 409
    assert resp.json()["reason"] == "last_owner"


def test_remove_member_in_a_concurrently_deleted_community_gets_the_gate_404() -> None:
    # The removal waited for the community's deletion (#4021).
    url = f"/api/communities/{uuid.uuid4()}/members/{uuid.uuid4()}"
    gate = _client(_app(member=False, allow=True, remove_uc=_FakeUseCase())).delete(url)
    app = _app(
        member=True,
        allow=True,
        remove_uc=_FakeUseCase(error=CommunityNotFoundError("x")),
    )
    resp = _client(app).delete(url)
    assert resp.status_code == 404
    assert resp.json() == gate.json()


# --- set roles --------------------------------------------------------------


def _roles_url() -> str:
    return f"/api/communities/{uuid.uuid4()}/members/{uuid.uuid4()}/roles"


def _roles_body() -> dict[str, list[str]]:
    return {
        "role_ids": [str(uuid.uuid4())],
        "expected_role_ids": [str(uuid.uuid4())],
    }


def _change(*, assigned: int, unassigned: int) -> MemberRolesChange:
    return MemberRolesChange(
        assigned={RoleId.new() for _ in range(assigned)},
        unassigned={RoleId.new() for _ in range(unassigned)},
    )


def test_set_roles_returns_204_and_audits_each_role_changed() -> None:
    change = _change(assigned=2, unassigned=1)
    app = _app(member=True, allow=True, roles_uc=_FakeUseCase(result=change))
    recorder = RecordingAuditRecorder()
    app.dependency_overrides[get_audit_recorder] = lambda: recorder
    target = uuid.uuid4()
    resp = _client(app).put(
        f"/api/communities/{uuid.uuid4()}/members/{target}/roles", json=_roles_body()
    )
    assert resp.status_code == 204
    assert [(e.operation, e.target_id) for e in recorder.events] == [
        ("role:assign", target),
        ("role:assign", target),
        ("role:unassign", target),
    ]


def test_set_roles_without_permission_gets_403() -> None:
    app = _app(member=True, allow=False, roles_uc=_FakeUseCase())
    resp = _client(app).put(_roles_url(), json=_roles_body())
    assert resp.status_code == 403
    assert resp.json()["permission"] == "role:manage"


def test_set_roles_non_member_gets_404() -> None:
    app = _app(member=False, allow=True, roles_uc=_FakeUseCase())
    resp = _client(app).put(_roles_url(), json=_roles_body())
    assert resp.status_code == 404


def test_set_roles_cross_community_returns_404() -> None:
    app = _app(
        member=True, allow=True, roles_uc=_FakeUseCase(error=RoleNotFoundError("x"))
    )
    resp = _client(app).put(_roles_url(), json=_roles_body())
    assert resp.status_code == 404


def test_set_roles_in_a_concurrently_deleted_community_gets_the_gate_404() -> None:
    # The change waited for the community's deletion (#4021).
    url = _roles_url()
    body = _roles_body()
    gate = _client(_app(member=False, allow=True, roles_uc=_FakeUseCase())).put(
        url, json=body
    )
    app = _app(
        member=True,
        allow=True,
        roles_uc=_FakeUseCase(error=CommunityNotFoundError("x")),
    )
    resp = _client(app).put(url, json=body)
    assert resp.status_code == 404
    assert resp.json() == gate.json()


def test_set_roles_whose_gate_was_revoked_meanwhile_gets_the_gate_403() -> None:
    # role:manage was revoked after the gate admitted the caller (#3245): the
    # answer is the one the gate now gives.
    url = _roles_url()
    body = _roles_body()
    gate = _client(_app(member=True, allow=False, roles_uc=_FakeUseCase())).put(
        url, json=body
    )
    app = _app(
        member=True,
        allow=True,
        roles_uc=_FakeUseCase(error=GatePermissionMissingError("role:manage")),
    )
    resp = _client(app).put(url, json=body)
    assert resp.status_code == 403
    assert resp.json() == gate.json()


@pytest.mark.parametrize("field", ["role_ids", "expected_role_ids"])
def test_set_roles_invalid_role_id_returns_422(field: str) -> None:
    app = _app(member=True, allow=True, roles_uc=_FakeUseCase())
    resp = _client(app).put(_roles_url(), json=_roles_body() | {field: ["not-a-uuid"]})
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_role_id"


def test_set_roles_ceiling_exceeded_returns_403() -> None:
    app = _app(
        member=True,
        allow=True,
        roles_uc=_FakeUseCase(
            error=PermissionCeilingExceededError(["community:delete"])
        ),
    )
    resp = _client(app).put(_roles_url(), json=_roles_body())
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "permission_ceiling"
    assert body["permissions"] == ["community:delete"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (LastOwnerRemovalError("x"), "last_owner"),
        (MemberRolesChangedError("x"), "roles_changed"),
    ],
)
def test_set_roles_conflict_returns_409(error: Exception, reason: str) -> None:
    app = _app(member=True, allow=True, roles_uc=_FakeUseCase(error=error))
    resp = _client(app).put(_roles_url(), json=_roles_body())
    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
