"""Representative recording coverage (FR-AUD-1).

Proves the recorder is invoked from the routes with the right operation code and
outcome for a representative sample across contexts, and that some refusals
record nothing. The recorder is faked, so this asserts the edge wiring, not
persistence.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.community.domain.entities import (
    Community,
    Membership,
    ResourceGrant,
    Role,
)
from mc_server_dashboard_api.community.domain.errors import (
    CommunityAlreadyExistsError,
    InvalidCommunityNameError,
    OwnerUserNotFoundError,
)
from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    CommunityName,
    MembershipId,
    Permission,
    ResourceGrantId,
    ResourceRef,
    RoleId,
    RoleName,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_add_member,
    get_add_player,
    get_attach_group,
    get_audit_recorder,
    get_create_grant,
    get_create_group,
    get_create_role,
    get_create_schedule,
    get_create_server,
    get_current_user,
    get_delete_community,
    get_delete_group,
    get_delete_role,
    get_delete_schedule,
    get_delete_server,
    get_detach_group,
    get_login,
    get_membership_visibility,
    get_permission_checker,
    get_provision_community,
    get_read_server,
    get_refresh_session,
    get_remove_member,
    get_remove_player,
    get_rename_community,
    get_rename_group,
    get_restart_server,
    get_restore_session,
    get_revoke_grant,
    get_send_server_command,
    get_set_worker_drain,
    get_start_server,
    get_update_role,
    get_update_schedule,
    get_update_server,
    get_upload_backup,
)
from mc_server_dashboard_api.identity.application.login import LoginResult
from mc_server_dashboard_api.identity.application.restore_session import RestoreResult
from mc_server_dashboard_api.identity.application.token_pair import TokenPair
from mc_server_dashboard_api.identity.domain.errors import (
    InvalidCredentialsError,
    InvalidRefreshTokenError,
    PasswordVerificationUnavailableError,
    RefreshTokenReuseError,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.control_plane import NoWorkerState
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    LifecycleLockLostError,
    LifecycleTransitionConflictError,
    NoEligibleWorkerError,
    ServerCreationIncompleteError,
    ServerNotRunningError,
)
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    PlayerGroup,
)
from mc_server_dashboard_api.servers.domain.schedule import (
    Cadence,
    Schedule,
    ScheduleAction,
    ScheduleId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.identity.fakes import make_user

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = uuid.uuid4()


class _FakeVisibility(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return True


class _FakeChecker(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return True


class _FakeUseCase:
    def __init__(self, *, result: object = None, error: Exception | None = None):
        self._result = result
        self._error = error

    async def __call__(self, **kwargs: object) -> object:
        if self._error is not None:
            raise self._error
        return self._result


def _client(app: object) -> TestClient:
    return enter_client(TestClient(app))  # type: ignore[arg-type]


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _base_app(recorder: RecordingAuditRecorder, *, platform_admin: bool = False):  # type: ignore[no-untyped-def]
    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user()
    user.is_platform_admin = platform_admin
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_audit_recorder] = lambda: recorder
    app.dependency_overrides[get_membership_visibility] = _FakeVisibility
    app.dependency_overrides[get_permission_checker] = _FakeChecker
    return app, user


def test_login_success_records_success_with_actor() -> None:
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    actor = uuid.uuid4()
    app.dependency_overrides[get_login] = lambda: _FakeUseCase(
        result=LoginResult(
            pair=TokenPair(access_token="a", refresh_token="r"), user_id=actor
        )
    )
    client = _client(app)

    resp = client.post("/api/auth/login", json={"username": "alice", "password": "x"})

    assert resp.status_code == 200
    assert len(recorder.events) == 1
    assert recorder.events[0].operation == ops.AUTH_LOGIN
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].actor_id == actor


def test_login_failure_records_denied_without_actor() -> None:
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_login] = lambda: _FakeUseCase(
        error=InvalidCredentialsError()
    )
    client = _client(app)

    resp = client.post("/api/auth/login", json={"username": "alice", "password": "x"})

    assert resp.status_code == 401
    assert len(recorder.events) == 1
    assert recorder.events[0].operation == ops.AUTH_LOGIN
    assert recorder.events[0].outcome is Outcome.DENIED
    # Failure stays unattributed (enumeration defence, AUTH_API.md Section 6).
    assert recorder.events[0].actor_id is None


def test_login_refused_before_its_password_is_judged_records_nothing() -> None:
    # A lockout or the IP throttle: a client could add rows at its request rate.
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_login] = lambda: _FakeUseCase(
        error=InvalidCredentialsError(retry_after=300)
    )
    client = _client(app)

    resp = client.post("/api/auth/login", json={"username": "alice", "password": "x"})

    assert resp.status_code == 401
    assert recorder.events == []


def test_login_hasher_failure_records_nothing() -> None:
    # The password was never judged, so a 503 login is neither a success
    # nor a failure and writes no audit row (AUTH_API.md Section 6).
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_login] = lambda: _FakeUseCase(
        error=PasswordVerificationUnavailableError()
    )
    client = _client(app)

    resp = client.post("/api/auth/login", json={"username": "alice", "password": "x"})

    assert resp.status_code == 503
    assert recorder.events == []


def test_refresh_success_records_success() -> None:
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_refresh_session] = lambda: _FakeUseCase(
        result=TokenPair(access_token="a2", refresh_token="r2")
    )
    client = _client(app)

    resp = client.post("/api/auth/refresh", json={"refresh_token": "r1"})

    assert resp.status_code == 200
    assert len(recorder.events) == 1
    assert recorder.events[0].operation == ops.AUTH_REFRESH
    assert recorder.events[0].outcome is Outcome.SUCCESS


def test_refresh_reuse_records_denied_with_actor() -> None:
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    affected = uuid.uuid4()
    app.dependency_overrides[get_refresh_session] = lambda: _FakeUseCase(
        error=RefreshTokenReuseError(affected)
    )
    client = _client(app)

    resp = client.post("/api/auth/refresh", json={"refresh_token": "reused"})

    assert resp.status_code == 401
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.AUTH_REFRESH_REUSE
    assert event.outcome is Outcome.DENIED
    assert event.actor_id == affected
    assert event.target_id == affected


def test_refresh_invalid_token_records_nothing() -> None:
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_refresh_session] = lambda: _FakeUseCase(
        error=InvalidRefreshTokenError()
    )
    client = _client(app)

    resp = client.post("/api/auth/refresh", json={"refresh_token": "stale"})

    assert resp.status_code == 401
    # A plain bad/expired token is not a theft signal: no row (AUTH_API.md Section 6).
    assert recorder.events == []


def test_session_restore_success_records_success_with_actor() -> None:
    # Restore never rotates, so it raises no reuse signal; the SUCCESS row makes
    # session-restore activity visible to operators.
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    actor = uuid.uuid4()
    app.dependency_overrides[get_restore_session] = lambda: _FakeUseCase(
        result=RestoreResult(access_token="a3", user_id=actor)
    )
    client = _client(app)
    client.cookies.set("mcd_refresh", "live-cookie")

    resp = client.post("/api/auth/session")

    assert resp.status_code == 200
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.AUTH_SESSION_RESTORE
    assert event.outcome is Outcome.SUCCESS
    assert event.actor_id == actor
    assert event.target_type == ops.TARGET_USER
    assert event.target_id == actor


def test_session_restore_invalid_token_records_nothing() -> None:
    # A missing/invalid cookie stays a silent 401 with no row, as a plain bad
    # token on /refresh does.
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_restore_session] = lambda: _FakeUseCase(
        error=InvalidRefreshTokenError()
    )
    client = _client(app)
    client.cookies.set("mcd_refresh", "stale-cookie")

    resp = client.post("/api/auth/session")

    assert resp.status_code == 401
    assert recorder.events == []


def test_provision_community_records_success() -> None:
    recorder = RecordingAuditRecorder()
    app, user = _base_app(recorder, platform_admin=True)
    community = Community(
        id=CommunityId.new(),
        name=CommunityName("guild"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    app.dependency_overrides[get_provision_community] = lambda: _FakeUseCase(
        result=community
    )
    client = _client(app)

    resp = client.post(
        "/api/communities",
        json={"name": "guild", "owner_user_id": str(uuid.uuid4())},
    )

    assert resp.status_code == 201
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.COMMUNITY_PROVISION
    assert event.outcome is Outcome.SUCCESS
    assert event.actor_id == user.id.value
    assert event.community_id == community.id.value
    assert event.target_id == community.id.value


def test_create_server_records_success() -> None:
    recorder = RecordingAuditRecorder()
    app, user = _base_app(recorder)
    server = Server(
        id=ServerId.new(),
        community_id=ServersCommunityId(_COMMUNITY),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.20.4",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )
    app.dependency_overrides[get_create_server] = lambda: _FakeUseCase(result=server)
    client = _client(app)

    resp = client.post(
        f"/api/communities/{_COMMUNITY}/servers",
        json={
            "name": "survival",
            "mc_edition": "java",
            "mc_version": "1.20.4",
            "server_type": "vanilla",
        },
    )

    assert resp.status_code == 201
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.SERVER_CREATE
    assert event.outcome is Outcome.SUCCESS
    assert event.actor_id == user.id.value
    assert event.community_id == _COMMUNITY
    assert event.target_id == server.id.value


def test_start_server_transition_conflict_records_denied() -> None:
    recorder = RecordingAuditRecorder()
    app, user = _base_app(recorder)
    app.dependency_overrides[get_start_server] = lambda: _FakeUseCase(
        error=LifecycleTransitionConflictError()
    )
    client = _client(app)

    resp = client.post(f"/api/communities/{_COMMUNITY}/servers/{uuid.uuid4()}/start")

    assert resp.status_code == 409
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.SERVER_START
    # A refused state transition is a DENIED outcome.
    assert event.outcome is Outcome.DENIED
    assert event.actor_id == user.id.value
    assert event.community_id == _COMMUNITY


def test_start_of_a_server_whose_creation_did_not_finish_records_denied() -> None:
    # A refusal of the server's state, as a start that was never going to
    # succeed, so a 409 and a DENIED outcome.
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_start_server] = lambda: _FakeUseCase(
        error=ServerCreationIncompleteError()
    )
    client = _client(app)

    resp = client.post(f"/api/communities/{_COMMUNITY}/servers/{uuid.uuid4()}/start")

    assert resp.status_code == 409
    assert resp.json()["reason"] == "creation_incomplete"
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.SERVER_START, Outcome.DENIED)
    ]


def test_start_server_no_eligible_worker_records_error() -> None:
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_start_server] = lambda: _FakeUseCase(
        error=NoEligibleWorkerError("x", worker_state=NoWorkerState.NOT_CONNECTED)
    )
    client = _client(app)

    resp = client.post(f"/api/communities/{_COMMUNITY}/servers/{uuid.uuid4()}/start")

    assert resp.status_code == 503
    assert len(recorder.events) == 1
    # A transient fleet failure is an ERROR outcome.
    assert recorder.events[0].outcome is Outcome.ERROR


def test_start_server_unavailable_worker_backend_records_error() -> None:
    # The Worker's backend did not answer: rendered 503, so it is
    # the transient ERROR outcome, not a DENIED refusal.
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_start_server] = lambda: _FakeUseCase(
        error=CommandDispatchError("x", reason="worker_unavailable")
    )
    client = _client(app)

    resp = client.post(f"/api/communities/{_COMMUNITY}/servers/{uuid.uuid4()}/start")

    assert resp.status_code == 503
    assert [e.outcome for e in recorder.events] == [Outcome.ERROR]


def test_start_server_that_lost_its_lifecycle_lock_records_error() -> None:
    # The start's lifecycle lock was lost before its flip: rendered
    # 503, so it is the transient ERROR outcome, as a store outage is.
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder)
    app.dependency_overrides[get_start_server] = lambda: _FakeUseCase(
        error=LifecycleLockLostError("x")
    )
    client = _client(app)

    resp = client.post(f"/api/communities/{_COMMUNITY}/servers/{uuid.uuid4()}/start")

    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    assert [e.outcome for e in recorder.events] == [Outcome.ERROR]


def test_set_worker_drain_records_success() -> None:
    recorder = RecordingAuditRecorder()
    app, user = _base_app(recorder, platform_admin=True)
    app.dependency_overrides[get_set_worker_drain] = lambda: _FakeUseCase(result=0)
    client = _client(app)
    worker_id = uuid.uuid4()

    resp = client.put(f"/api/workers/{worker_id}/drain")

    assert resp.status_code == 200
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.WORKER_DRAIN_SET
    assert event.outcome is Outcome.SUCCESS
    assert event.actor_id == user.id.value
    assert event.target_type == ops.TARGET_WORKER
    assert event.target_id == worker_id


def test_clear_worker_drain_records_success() -> None:
    recorder = RecordingAuditRecorder()
    app, user = _base_app(recorder, platform_admin=True)
    app.dependency_overrides[get_set_worker_drain] = lambda: _FakeUseCase(result=0)
    client = _client(app)
    worker_id = uuid.uuid4()

    resp = client.delete(f"/api/workers/{worker_id}/drain")

    assert resp.status_code == 204
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.WORKER_DRAIN_CLEAR
    assert event.outcome is Outcome.SUCCESS
    assert event.actor_id == user.id.value
    assert event.target_type == ops.TARGET_WORKER
    assert event.target_id == worker_id


def test_set_worker_drain_unknown_worker_records_nothing() -> None:
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder, platform_admin=True)
    app.dependency_overrides[get_set_worker_drain] = lambda: _FakeUseCase(result=None)
    client = _client(app)

    resp = client.put("/api/workers/ghost/drain")

    assert resp.status_code == 404
    assert recorder.events == []


_SERVER = uuid.uuid4()
_TARGET = uuid.uuid4()
_PLAYER = uuid.uuid4()
_C = f"/api/communities/{_COMMUNITY}"
_S = f"{_C}/servers/{_SERVER}"


def _server() -> Server:
    return Server(
        id=ServerId(_SERVER),
        community_id=ServersCommunityId(_COMMUNITY),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.20.4",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


_MEMBERSHIP = Membership(
    id=MembershipId.new(),
    user_id=UserId(_TARGET),
    community_id=CommunityId(_COMMUNITY),
    created_at=_NOW,
)
_GRANT = ResourceGrant(
    id=ResourceGrantId(_TARGET),
    membership_id=MembershipId.new(),
    user_id=UserId(uuid.uuid4()),
    community_id=CommunityId(_COMMUNITY),
    resource_type="server",
    resource_id=_SERVER,
    permissions={Permission("server:start")},
    created_at=_NOW,
    updated_at=_NOW,
)
_ROLE = Role(
    id=RoleId(_TARGET),
    community_id=CommunityId(_COMMUNITY),
    name=RoleName("mods"),
    permissions={Permission("server:start")},
    created_at=_NOW,
    updated_at=_NOW,
)
_COMMUNITY_ENTITY = Community(
    id=CommunityId(_COMMUNITY),
    name=CommunityName("guild"),
    created_at=_NOW,
    updated_at=_NOW,
)
_GROUP = PlayerGroup(
    id=GroupId(_TARGET),
    community_id=ServersCommunityId(_COMMUNITY),
    name=GroupName("admins"),
    kind=GroupKind.OP,
    players=[],
)
_SCHEDULE = Schedule(
    id=ScheduleId(_TARGET),
    server_id=ServerId(_SERVER),
    name="nightly",
    action=ScheduleAction.RESTART,
    cadence=Cadence.from_interval(3600),
    enabled=True,
    created_at=_NOW,
    updated_at=_NOW,
    next_run_at=_NOW,
)
_BACKUP = Backup(
    id=BackupId(_TARGET),
    server_id=ServerId(_SERVER),
    storage_ref="ref",
    size_bytes=9,
    source=BackupSource.UPLOADED,
    health=BackupHealth.UNKNOWN,
    created_by=uuid.uuid4(),
    created_at=_NOW,
)


@dataclass(frozen=True)
class _Row:
    """One mutating route, its faked use cases, and the one row it must record."""

    method: str
    path: str
    fakes: Mapping[Callable[..., object], _FakeUseCase]
    status: int
    expected: tuple[str, Outcome, str | None]
    request: Mapping[str, Any] = field(default_factory=dict)
    platform_admin: bool = False


def _ok(result: object = None) -> _FakeUseCase:
    return _FakeUseCase(result=result)


def _provision_refused(error: Exception, status: int) -> _Row:
    # A refused provisioning creates no community, so its row has no target.
    return _Row(
        "POST",
        "/api/communities",
        {get_provision_community: _FakeUseCase(error=error)},
        status,
        (ops.COMMUNITY_PROVISION, Outcome.DENIED, None),
        {"json": {"name": "guild", "owner_user_id": str(_TARGET)}},
        platform_admin=True,
    )


_ROWS = [
    pytest.param(
        _Row(
            "POST",
            f"{_C}/members",
            {get_add_member: _ok(_MEMBERSHIP)},
            201,
            (ops.MEMBER_ADD, Outcome.SUCCESS, ops.TARGET_USER),
            {"json": {"user_id": str(_TARGET)}},
        ),
        id="member:add",
    ),
    pytest.param(
        _Row(
            "DELETE",
            f"{_C}/members/{_TARGET}",
            {get_remove_member: _ok()},
            204,
            (ops.MEMBER_REMOVE, Outcome.SUCCESS, ops.TARGET_USER),
        ),
        id="member:remove",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_C}/grants",
            {get_create_grant: _ok(_GRANT)},
            201,
            (ops.GRANT_CREATE, Outcome.SUCCESS, ops.TARGET_GRANT),
            {
                "json": {
                    "user_id": str(uuid.uuid4()),
                    "resource_type": "server",
                    "resource_id": str(_SERVER),
                    "permissions": ["server:start"],
                }
            },
        ),
        id="grant:create",
    ),
    pytest.param(
        _Row(
            "DELETE",
            f"{_C}/grants/{_TARGET}",
            {get_revoke_grant: _ok()},
            204,
            (ops.GRANT_REVOKE, Outcome.SUCCESS, ops.TARGET_GRANT),
        ),
        id="grant:revoke",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_C}/roles",
            {get_create_role: _ok(_ROLE)},
            201,
            (ops.ROLE_CREATE, Outcome.SUCCESS, ops.TARGET_ROLE),
            {"json": {"name": "mods", "permissions": ["server:start"]}},
        ),
        id="role:create",
    ),
    pytest.param(
        _Row(
            "PATCH",
            f"{_C}/roles/{_TARGET}",
            {get_update_role: _ok(_ROLE)},
            200,
            (ops.ROLE_UPDATE, Outcome.SUCCESS, ops.TARGET_ROLE),
            {"json": {"name": "mods"}},
        ),
        id="role:update",
    ),
    pytest.param(
        _Row(
            "DELETE",
            f"{_C}/roles/{_TARGET}",
            {get_delete_role: _ok()},
            204,
            (ops.ROLE_DELETE, Outcome.SUCCESS, ops.TARGET_ROLE),
        ),
        id="role:delete",
    ),
    pytest.param(
        _Row(
            "PATCH",
            _C,
            {get_rename_community: _ok(_COMMUNITY_ENTITY)},
            200,
            (ops.COMMUNITY_UPDATE, Outcome.SUCCESS, ops.TARGET_COMMUNITY),
            {"json": {"name": "guild"}},
        ),
        id="community:update",
    ),
    pytest.param(
        _Row(
            "DELETE",
            _C,
            {get_delete_community: _ok()},
            204,
            (ops.COMMUNITY_DELETE, Outcome.SUCCESS, ops.TARGET_COMMUNITY),
        ),
        id="community:delete",
    ),
    pytest.param(
        _provision_refused(OwnerUserNotFoundError(), 422),
        id="community:provision-owner_not_found",
    ),
    pytest.param(
        _provision_refused(CommunityAlreadyExistsError(), 409),
        id="community:provision-name_taken",
    ),
    pytest.param(
        _provision_refused(InvalidCommunityNameError(), 422),
        id="community:provision-invalid_name",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_C}/groups",
            {get_create_group: _ok(_GROUP)},
            201,
            (ops.GROUP_CREATE, Outcome.SUCCESS, ops.TARGET_GROUP),
            {"json": {"name": "admins", "kind": "op"}},
        ),
        id="group:create",
    ),
    pytest.param(
        _Row(
            "PATCH",
            f"{_C}/groups/{_TARGET}",
            {get_rename_group: _ok(_GROUP)},
            200,
            (ops.GROUP_UPDATE, Outcome.SUCCESS, ops.TARGET_GROUP),
            {"json": {"name": "admins"}},
        ),
        id="group:update",
    ),
    pytest.param(
        _Row(
            "DELETE",
            f"{_C}/groups/{_TARGET}",
            {get_delete_group: _ok()},
            204,
            (ops.GROUP_DELETE, Outcome.SUCCESS, ops.TARGET_GROUP),
        ),
        id="group:delete",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_C}/groups/{_TARGET}/players",
            {get_add_player: _ok(_GROUP)},
            200,
            (ops.GROUP_PLAYER_ADD, Outcome.SUCCESS, ops.TARGET_GROUP),
            {"json": {"uuid": str(_PLAYER), "username": "jeb_"}},
        ),
        id="group:player_add",
    ),
    pytest.param(
        _Row(
            "DELETE",
            f"{_C}/groups/{_TARGET}/players/{_PLAYER}",
            {get_remove_player: _ok(_GROUP)},
            200,
            (ops.GROUP_PLAYER_REMOVE, Outcome.SUCCESS, ops.TARGET_GROUP),
        ),
        id="group:player_remove",
    ),
    pytest.param(
        _Row(
            "PUT",
            f"{_C}/groups/{_TARGET}/servers/{_SERVER}",
            {get_attach_group: _ok()},
            204,
            (ops.GROUP_ATTACH, Outcome.SUCCESS, ops.TARGET_GROUP),
        ),
        id="group:attach",
    ),
    pytest.param(
        _Row(
            "DELETE",
            f"{_C}/groups/{_TARGET}/servers/{_SERVER}",
            {get_detach_group: _ok()},
            204,
            (ops.GROUP_DETACH, Outcome.SUCCESS, ops.TARGET_GROUP),
        ),
        id="group:detach",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_S}/schedules",
            {get_create_schedule: _ok(_SCHEDULE)},
            201,
            (ops.SCHEDULE_CREATE, Outcome.SUCCESS, ops.TARGET_SCHEDULE),
            {
                "json": {
                    "name": "nightly",
                    "action": "restart",
                    "interval_seconds": 3600,
                }
            },
        ),
        id="schedule:create",
    ),
    pytest.param(
        _Row(
            "PATCH",
            f"{_S}/schedules/{_TARGET}",
            {get_update_schedule: _ok(_SCHEDULE)},
            200,
            (ops.SCHEDULE_UPDATE, Outcome.SUCCESS, ops.TARGET_SCHEDULE),
            {"json": {"enabled": True}},
        ),
        id="schedule:update",
    ),
    pytest.param(
        _Row(
            "DELETE",
            f"{_S}/schedules/{_TARGET}",
            {get_delete_schedule: _ok()},
            204,
            (ops.SCHEDULE_DELETE, Outcome.SUCCESS, ops.TARGET_SCHEDULE),
        ),
        id="schedule:delete",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_S}/backups/upload",
            {get_upload_backup: _ok(_BACKUP)},
            201,
            (ops.BACKUP_UPLOAD, Outcome.SUCCESS, ops.TARGET_BACKUP),
            {"files": {"file": ("backup.tar.gz", b"\x1f\x8b", "application/gzip")}},
        ),
        id="backup:upload",
    ),
    pytest.param(
        _Row(
            "PATCH",
            _S,
            {get_update_server: _ok(_server())},
            200,
            (ops.SERVER_UPDATE, Outcome.SUCCESS, ops.TARGET_SERVER),
            {"json": {"name": "survival"}},
        ),
        id="server:update",
    ),
    pytest.param(
        _Row(
            "DELETE",
            _S,
            {get_delete_server: _ok()},
            204,
            (ops.SERVER_DELETE, Outcome.SUCCESS, ops.TARGET_SERVER),
        ),
        id="server:delete",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_S}/start",
            {get_start_server: _ok(_server()), get_read_server: _ok(_server())},
            200,
            (ops.SERVER_START, Outcome.SUCCESS, ops.TARGET_SERVER),
        ),
        id="server:start",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_S}/restart",
            {get_restart_server: _ok(_server())},
            200,
            (ops.SERVER_RESTART, Outcome.SUCCESS, ops.TARGET_SERVER),
        ),
        id="server:restart",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_S}/restart",
            {
                get_restart_server: _FakeUseCase(
                    error=LifecycleTransitionConflictError()
                )
            },
            409,
            (ops.SERVER_RESTART, Outcome.DENIED, ops.TARGET_SERVER),
        ),
        id="server:restart-refused",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_S}/command",
            {get_send_server_command: _ok("done")},
            200,
            (ops.SERVER_COMMAND, Outcome.SUCCESS, ops.TARGET_SERVER),
            {"json": {"line": "say hi"}},
        ),
        id="server:command",
    ),
    pytest.param(
        _Row(
            "POST",
            f"{_S}/command",
            {get_send_server_command: _FakeUseCase(error=ServerNotRunningError())},
            409,
            (ops.SERVER_COMMAND, Outcome.DENIED, ops.TARGET_SERVER),
            {"json": {"line": "say hi"}},
        ),
        id="server:command-refused",
    ),
]


def _provide(fake: _FakeUseCase) -> Callable[[], _FakeUseCase]:
    return lambda: fake


@pytest.mark.parametrize("row", _ROWS)
def test_route_records_its_one_audit_row(row: _Row) -> None:
    # The whole event list, so a missing row, a second row, a wrong operation
    # name, outcome or target type each fails.
    recorder = RecordingAuditRecorder()
    app, _ = _base_app(recorder, platform_admin=row.platform_admin)
    for dependency, fake in row.fakes.items():
        app.dependency_overrides[dependency] = _provide(fake)

    resp = _client(app).request(row.method, row.path, **row.request)

    assert resp.status_code == row.status
    assert [(e.operation, e.outcome, e.target_type) for e in recorder.events] == [
        row.expected
    ]
