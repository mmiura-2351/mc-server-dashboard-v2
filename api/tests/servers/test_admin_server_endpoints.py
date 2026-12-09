"""Endpoint tests for the platform-admin server cleanup routes (issue #3275).

A platform admin who is not a member of a community may list its servers with
the fields a stop and a delete need, stop one and delete one, under
``/admin/communities/{community_id}/servers``. Everything else about a server
stays membership-scoped. In-process via FastAPI's TestClient with the use cases
and authorization Ports faked (NFR-TEST-1, no database).
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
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
    get_audit_recorder,
    get_clear_torn_working_set,
    get_count_running_servers,
    get_current_user,
    get_delete_server,
    get_list_servers,
    get_membership_visibility,
    get_permission_checker,
    get_stop_server,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.application.manage_server import (
    CountRunningServers,
)
from mc_server_dashboard_api.servers.application.torn_working_set import (
    ClearTornWorkingSet,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import FakeUnitOfWork

_NOW = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)


class _NonMember(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return False


class _AllowAll(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return True


class _FakeUseCase:
    def __init__(self, *, result: object = None) -> None:
        self._result = result
        self.calls: list[dict[str, object]] = []

    async def __call__(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        return self._result


def _server(
    community_id: uuid.UUID,
    *,
    name: str = "survival",
    desired: DesiredState = DesiredState.RUNNING,
    observed: ObservedState = ObservedState.RUNNING,
    worker: WorkerId | None = None,
    refusal: FinalSnapshotRefusal | None = None,
    torn: WorkerId | None = None,
) -> Server:
    return Server(
        id=ServerId(uuid.uuid4()),
        community_id=ServersCommunityId(community_id),
        name=ServerName(name),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={"motd": "secret"},
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=worker,
        created_at=_NOW,
        updated_at=_NOW,
        final_snapshot_refusal=refusal,
        working_set_torn_worker_id=torn,
    )


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _client(
    user: User,
    *,
    list_: _FakeUseCase | None = None,
    stop: _FakeUseCase | None = None,
    delete: _FakeUseCase | None = None,
    clear: _FakeUseCase | ClearTornWorkingSet | None = None,
    count: _FakeUseCase | CountRunningServers | None = None,
    recorder: RecordingAuditRecorder | None = None,
) -> TestClient:
    app = _shared_app
    app.dependency_overrides[get_current_user] = lambda: user
    # Never a member of the community the request names.
    app.dependency_overrides[get_membership_visibility] = _NonMember
    app.dependency_overrides[get_permission_checker] = _AllowAll
    if list_ is not None:
        app.dependency_overrides[get_list_servers] = lambda: list_
    if stop is not None:
        app.dependency_overrides[get_stop_server] = lambda: stop
    if delete is not None:
        app.dependency_overrides[get_delete_server] = lambda: delete
    if clear is not None:
        app.dependency_overrides[get_clear_torn_working_set] = lambda: clear
    if count is not None:
        app.dependency_overrides[get_count_running_servers] = lambda: count
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return enter_client(TestClient(app))


def _admin() -> User:
    return make_user(username="root", email="root@example.com", is_platform_admin=True)


_CLEANUP_FIELDS = {
    "id",
    "name",
    "desired_state",
    "observed_state",
    "worker_assigned",
    "final_snapshot_refusal",
    "working_set_torn_worker_id",
}


def test_non_member_admin_lists_a_community_s_servers_with_cleanup_fields_only() -> (
    None
):
    community = uuid.uuid4()
    running = _server(community, name="survival", worker=WorkerId(uuid.uuid4()))
    # Held by its Worker's refused final snapshot (#4344), which also holds
    # its working set torn (#3204).
    holder = WorkerId(uuid.uuid4())
    held = _server(
        community,
        name="creative",
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
        worker=holder,
        refusal=FinalSnapshotRefusal.BUSY,
        torn=holder,
    )
    list_ = _FakeUseCase(result=[running, held])

    resp = _client(_admin(), list_=list_).get(
        f"/api/admin/communities/{community}/servers"
    )

    assert resp.status_code == 200
    assert resp.json() == [
        {
            "id": str(running.id.value),
            "name": "survival",
            "desired_state": "running",
            "observed_state": "running",
            "worker_assigned": True,
            "final_snapshot_refusal": None,
            "working_set_torn_worker_id": None,
        },
        {
            "id": str(held.id.value),
            "name": "creative",
            "desired_state": "stopped",
            "observed_state": "stopped",
            "worker_assigned": True,
            "final_snapshot_refusal": "busy",
            "working_set_torn_worker_id": str(holder.value),
        },
    ]
    assert all(set(row) == _CLEANUP_FIELDS for row in resp.json())
    assert list_.calls == [{"community_id": ServersCommunityId(community)}]


def test_non_member_admin_stops_a_server_through_stop_server_and_is_audited() -> None:
    admin = _admin()
    community = uuid.uuid4()
    server = _server(
        community, desired=DesiredState.STOPPED, observed=ObservedState.STOPPED
    )
    stop = _FakeUseCase(result=server)
    recorder = RecordingAuditRecorder()

    resp = _client(admin, stop=stop, recorder=recorder).post(
        f"/api/admin/communities/{community}/servers/{server.id.value}/stop"
    )

    assert resp.status_code == 200
    assert set(resp.json()) == _CLEANUP_FIELDS
    assert resp.json()["desired_state"] == "stopped"
    # The graceful stop the member route sends by default; no force.
    assert stop.calls == [
        {
            "community_id": ServersCommunityId(community),
            "server_id": server.id,
            "force": False,
        }
    ]
    assert recorder.events == [
        AuditEvent(
            operation="server:admin_stop",
            outcome=Outcome.SUCCESS,
            actor_id=admin.id.value,
            community_id=community,
            target_type="server",
            target_id=server.id.value,
        )
    ]


def test_non_member_admin_deletes_a_server_through_delete_server_and_is_audited() -> (
    None
):
    admin = _admin()
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    delete = _FakeUseCase()
    recorder = RecordingAuditRecorder()

    resp = _client(admin, delete=delete, recorder=recorder).delete(
        f"/api/admin/communities/{community}/servers/{server_id}"
    )

    assert resp.status_code == 204
    assert delete.calls == [
        {
            "community_id": ServersCommunityId(community),
            "server_id": ServerId(server_id),
        }
    ]
    assert recorder.events == [
        AuditEvent(
            operation="server:admin_delete",
            outcome=Outcome.SUCCESS,
            actor_id=admin.id.value,
            community_id=community,
            target_type="server",
            target_id=server_id,
        )
    ]


def test_non_member_admin_clears_a_torn_working_set_mark_and_is_audited() -> None:
    # Issue #3204: the mark that holds a server whose working set a Worker
    # found torn, cleared once the set is recovered.
    admin = _admin()
    community = uuid.uuid4()
    server = _server(
        community,
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
        torn=WorkerId(uuid.uuid4()),
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    recorder = RecordingAuditRecorder()

    resp = _client(admin, clear=ClearTornWorkingSet(uow=uow), recorder=recorder).post(
        f"/api/admin/communities/{community}/servers/{server.id.value}"
        "/clear-torn-working-set"
    )

    assert resp.status_code == 204
    assert uow.servers.by_id[server.id].working_set_torn_worker_id is None
    assert recorder.events == [
        AuditEvent(
            operation="server:admin_clear_torn_working_set",
            outcome=Outcome.SUCCESS,
            actor_id=admin.id.value,
            community_id=community,
            target_type="server",
            target_id=server.id.value,
        )
    ]


def test_admin_server_statistics_count_the_servers_observed_running() -> None:
    # Issue #4805: the Overview's figure is the observed state, in every
    # community, not the placement load. A drained server still running counts;
    # a server in any other observed state does not, whatever its intent.
    worker = WorkerId(uuid.uuid4())
    first, second = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    for server in [
        _server(first, desired=DesiredState.STOPPED, worker=worker),
        _server(second, worker=worker),
        *(
            _server(second, observed=observed, worker=worker)
            for observed in (
                ObservedState.STARTING,
                ObservedState.STOPPING,
                ObservedState.RESTARTING,
                ObservedState.CRASHED,
                ObservedState.UNKNOWN,
            )
        ),
        _server(first, desired=DesiredState.STOPPED, observed=ObservedState.STOPPED),
    ]:
        uow.servers.seed(server)

    resp = _client(_admin(), count=CountRunningServers(uow=uow)).get(
        "/api/admin/servers/statistics"
    )

    assert resp.status_code == 200
    assert resp.json() == {"running": 2}


def test_admin_server_statistics_refuse_a_user_who_is_not_a_platform_admin() -> None:
    count = _FakeUseCase(result=0)

    resp = _client(make_user(), count=count).get("/api/admin/servers/statistics")

    assert resp.status_code == 403
    assert count.calls == []


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", ""),
        ("POST", "/{server}/stop"),
        ("DELETE", "/{server}"),
        ("POST", "/{server}/clear-torn-working-set"),
    ],
    ids=["list", "stop", "delete", "clear-torn-working-set"],
)
def test_the_admin_cleanup_routes_refuse_a_user_who_is_not_a_platform_admin(
    method: str, suffix: str
) -> None:
    list_, stop, delete = _FakeUseCase(result=[]), _FakeUseCase(), _FakeUseCase()
    clear = _FakeUseCase()
    client = _client(make_user(), list_=list_, stop=stop, delete=delete, clear=clear)
    path = f"/api/admin/communities/{uuid.uuid4()}/servers" + suffix.format(
        server=uuid.uuid4()
    )

    resp = client.request(method, path)

    assert resp.status_code == 403
    assert list_.calls == stop.calls == delete.calls == clear.calls == []


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", "", None),
        ("GET", "/{server}", None),
        ("PATCH", "/{server}", {"config": {}}),
        ("POST", "/{server}/start", None),
        ("POST", "/{server}/command", {"line": "list"}),
        ("GET", "/{server}/files", None),
        ("GET", "/{server}/backups", None),
        ("POST", "/{server}/stop", None),
        ("DELETE", "/{server}", None),
    ],
    ids=[
        "full-list",
        "full-read",
        "configuration",
        "start",
        "console",
        "files",
        "backups",
        "member-stop",
        "member-delete",
    ],
)
def test_the_member_server_routes_stay_closed_to_a_non_member_admin(
    method: str, suffix: str, body: dict[str, object] | None
) -> None:
    client = _client(_admin())
    path = f"/api/communities/{uuid.uuid4()}/servers" + suffix.format(
        server=uuid.uuid4()
    )

    resp = client.request(method, path, json=body)

    assert resp.status_code == 404
    assert resp.json()["reason"] == "not_found"
