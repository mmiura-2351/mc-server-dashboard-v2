"""Endpoint tests for the player-group router (issue #276).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies the
two-layer gate per route (non-member -> 404, member-without-permission -> 403,
authorized -> 2xx), the domain-error -> HTTP mappings (unknown kind 422, duplicate
name 409, cross-community/missing 404), and that a mutation is audited. The
player lookup (issue #4984) runs its real use case over a fake directory.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    ResourceRef,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_add_player,
    get_attach_group,
    get_audit_recorder,
    get_create_group,
    get_current_user,
    get_delete_group,
    get_look_up_player,
    get_membership_visibility,
    get_permission_checker,
    get_read_group,
    get_remove_player,
    get_rename_group,
)
from mc_server_dashboard_api.servers.application.groups import LookUpPlayer
from mc_server_dashboard_api.servers.domain.errors import (
    CommunityNotFoundError,
    GroupNameAlreadyExistsError,
    GroupNotFoundError,
    InvalidGroupKindError,
    PlayerLookupFailedError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    Player,
    PlayerGroup,
)
from mc_server_dashboard_api.servers.domain.player_directory import PlayerDirectory
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_user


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


class _GrantedChecker(PermissionChecker):
    """Allows exactly the permission codes in ``granted``."""

    def __init__(self, granted: set[str]) -> None:
        self._granted = granted

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return operation.value in self._granted


class _FakeDirectory(PlayerDirectory):
    def __init__(
        self, *, player: Player | None = None, error: Exception | None = None
    ) -> None:
        self._player = player
        self._error = error
        self.names: list[str] = []

    async def find_java_player(self, name: str) -> Player | None:
        self.names.append(name)
        if self._error is not None:
            raise self._error
        return self._player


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


class _RecordingRecorder:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def record(self, event: object) -> None:
        self.events.append(event)


def _client(app: object) -> TestClient:
    return enter_client(TestClient(app))  # type: ignore[arg-type]


def _group(community: uuid.UUID, *, kind: GroupKind = GroupKind.OP) -> PlayerGroup:
    return PlayerGroup(
        id=GroupId.new(),
        community_id=ServersCommunityId(community),
        name=GroupName("admins"),
        kind=kind,
        players=[],
    )


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _app(
    *,
    member: bool,
    allow: bool,
    create: _FakeUseCase | None = None,
    read: _FakeUseCase | None = None,
    rename: _FakeUseCase | None = None,
    delete: _FakeUseCase | None = None,
    add_player: _FakeUseCase | None = None,
    remove_player: _FakeUseCase | None = None,
    attach: _FakeUseCase | None = None,
    recorder: _RecordingRecorder | None = None,
    look_up_player: LookUpPlayer | None = None,
    checker: PermissionChecker | None = None,
) -> object:
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: (
        checker if checker is not None else _FakeChecker(allow=allow)
    )
    if create is not None:
        app.dependency_overrides[get_create_group] = lambda: create
    if read is not None:
        app.dependency_overrides[get_read_group] = lambda: read
    if rename is not None:
        app.dependency_overrides[get_rename_group] = lambda: rename
    if delete is not None:
        app.dependency_overrides[get_delete_group] = lambda: delete
    if add_player is not None:
        app.dependency_overrides[get_add_player] = lambda: add_player
    if remove_player is not None:
        app.dependency_overrides[get_remove_player] = lambda: remove_player
    if attach is not None:
        app.dependency_overrides[get_attach_group] = lambda: attach
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    if look_up_player is not None:
        app.dependency_overrides[get_look_up_player] = lambda: look_up_player
    return app


# --- two-layer gate --------------------------------------------------------


def test_non_member_gets_404_on_create() -> None:
    app = _app(member=False, allow=True, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/groups", json={"name": "ops", "kind": "op"}
    )
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_create() -> None:
    app = _app(member=True, allow=False, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/groups", json={"name": "ops", "kind": "op"}
    )
    assert resp.status_code == 403


def test_authorized_member_creates_group_and_audits() -> None:
    community = uuid.uuid4()
    group = _group(community)
    recorder = _RecordingRecorder()
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(result=group),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community}/groups", json={"name": "admins", "kind": "op"}
    )
    assert resp.status_code == 201
    assert resp.json()["kind"] == "op"
    assert len(recorder.events) == 1


# --- error mappings --------------------------------------------------------


def test_create_unknown_kind_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=InvalidGroupKindError("banned")),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/groups", json={"name": "x", "kind": "banned"}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_group_kind"


def test_create_duplicate_name_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=GroupNameAlreadyExistsError("admins")),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/groups", json={"name": "admins", "kind": "op"}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "group_name_exists"


def test_create_in_a_concurrently_deleted_community_is_404() -> None:
    # issue #2924: the community is deleted between the authorization gate's
    # membership read and the group INSERT, so the row's FK to community is
    # violated at ``add``'s flush. The route answers with the same 404 the gate
    # itself raises a moment earlier for a community that is gone.
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(
            error=CommunityNotFoundError("fk_player_group_community_id_community")
        ),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/groups", json={"name": "admins", "kind": "op"}
    )
    assert resp.status_code == 404
    assert resp.json()["reason"] == "not_found"


def test_read_missing_group_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(error=GroupNotFoundError("x")),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/groups/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_attach_missing_server_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        attach=_FakeUseCase(error=ServerNotFoundError("x")),
        recorder=_RecordingRecorder(),
    )
    client = _client(app)
    resp = client.put(
        f"/api/communities/{uuid.uuid4()}/groups/{uuid.uuid4()}/servers/{uuid.uuid4()}"
    )
    assert resp.status_code == 404


def test_delete_group_returns_204() -> None:
    app = _app(
        member=True,
        allow=True,
        delete=_FakeUseCase(),
        recorder=_RecordingRecorder(),
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/groups/{uuid.uuid4()}")
    assert resp.status_code == 204


def test_delete_missing_group_is_404_and_not_audited() -> None:
    # A delete that waited behind another delete of the group finds it gone
    # (issue #4027): one GROUP_DELETE audit entry, the first delete's.
    recorder = _RecordingRecorder()
    app = _app(
        member=True,
        allow=True,
        delete=_FakeUseCase(error=GroupNotFoundError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/groups/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert recorder.events == []


# --- player lookup (issue #4984) --------------------------------------------

_JEB = Player(uuid.UUID("853c80ef3c3749fdaa49938b674adae6"), "jeb_")


def test_player_lookup_answers_the_directorys_uuid_and_spelling() -> None:
    directory = _FakeDirectory(player=_JEB)
    app = _app(member=True, allow=True, look_up_player=LookUpPlayer(directory))
    resp = _client(app).get(f"/api/communities/{uuid.uuid4()}/player-profiles/JEB_")
    assert resp.status_code == 200
    assert resp.json() == {
        "uuid": "853c80ef-3c37-49fd-aa49-938b674adae6",
        "username": "jeb_",
    }
    assert directory.names == ["JEB_"]


@pytest.mark.parametrize(
    ("error", "status_code", "reason"),
    [
        (None, 404, "player_not_found"),
        (PlayerLookupFailedError("HTTP 429"), 502, "player_lookup_failed"),
    ],
    ids=["no-player", "directory-failed"],
)
def test_player_lookup_maps_no_player_and_a_directory_failure(
    error: Exception | None, status_code: int, reason: str
) -> None:
    directory = _FakeDirectory(player=None, error=error)
    app = _app(member=True, allow=True, look_up_player=LookUpPlayer(directory))
    resp = _client(app).get(f"/api/communities/{uuid.uuid4()}/player-profiles/jeb_")
    assert resp.status_code == status_code
    assert resp.json()["reason"] == reason


@pytest.mark.parametrize(
    ("member", "status_code"),
    [(True, 403), (False, 404)],
    ids=["member-with-group-read-only", "non-member"],
)
def test_player_lookup_needs_group_manage(member: bool, status_code: int) -> None:
    directory = _FakeDirectory(player=_JEB)
    app = _app(
        member=member,
        allow=False,
        look_up_player=LookUpPlayer(directory),
        checker=_GrantedChecker({"group:read"}),
    )
    resp = _client(app).get(f"/api/communities/{uuid.uuid4()}/player-profiles/jeb_")
    assert resp.status_code == status_code
    assert directory.names == []
