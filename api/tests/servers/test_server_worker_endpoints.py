"""Endpoint tests for a server's pinned Worker (issue #4096).

``GET`` / ``PUT …/servers/{sid}/worker`` run the real use cases over the
in-memory unit of work, behind the real role+grant checker, so ``worker:manage``
is decided on the platform-admin flag as in production (NFR-TEST-1, no DB).
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.community.adapters.permission_checker import (
    RepositoryMembershipVisibility,
    RoleGrantPermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId,
    Permission,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_current_user,
    get_membership_visibility,
    get_permission_checker,
    get_read_server_worker,
    get_set_server_worker,
)
from mc_server_dashboard_api.servers.application.server_worker import (
    ReadServerWorker,
    SetServerWorker,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.community.fakes import FakeAuthzUnitOfWork
from tests.identity.fakes import make_user
from tests.servers.fakes import FakeUnitOfWork

_NOW = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.timezone.utc)

_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


class _Env:
    """A member of one community holding ``server:read`` and ``server:update``."""

    def __init__(self, *, platform_admin: bool, server: Server) -> None:
        user = make_user(is_platform_admin=platform_admin)
        user_id = uuid.uuid4()
        user.id = type(user.id)(user_id)
        authz_uow = FakeAuthzUnitOfWork()
        authz_uow.add_role(
            UserId(user_id),
            CommunityId(server.community_id.value),
            {Permission("server:read"), Permission("server:update")},
        )
        self.uow = FakeUnitOfWork()
        self.uow.servers.seed(server)
        self.recorder = RecordingAuditRecorder()
        overrides = _shared_app.dependency_overrides
        overrides[get_current_user] = lambda: user
        overrides[get_membership_visibility] = lambda: RepositoryMembershipVisibility(
            authz_uow
        )
        overrides[get_permission_checker] = lambda: RoleGrantPermissionChecker(
            authz_uow
        )
        overrides[get_read_server_worker] = lambda: ReadServerWorker(uow=self.uow)
        overrides[get_set_server_worker] = lambda: SetServerWorker(uow=self.uow)
        overrides[get_audit_recorder] = lambda: self.recorder
        self.client = enter_client(TestClient(_shared_app))
        self.server = server
        self.url = (
            f"/api/communities/{server.community_id.value}"
            f"/servers/{server.id.value}/worker"
        )

    def pin(self) -> WorkerId | None:
        return self.uow.servers.by_id[self.server.id].pinned_worker_id


def _server(
    *,
    desired: DesiredState = DesiredState.STOPPED,
    observed: ObservedState = ObservedState.STOPPED,
    assigned: WorkerId | None = None,
    pinned: WorkerId | None = None,
    deletion_incomplete: bool = False,
) -> Server:
    return Server(
        id=ServerId(uuid.uuid4()),
        community_id=ServersCommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=assigned,
        created_at=_NOW,
        updated_at=_NOW,
        pinned_worker_id=pinned,
        deletion_incomplete=deletion_incomplete,
    )


def test_a_platform_admin_sets_and_clears_the_pin() -> None:
    env = _Env(platform_admin=True, server=_server())
    worker = uuid.uuid4()

    put = env.client.put(env.url, json={"worker_id": str(worker)})

    assert (put.status_code, put.json()) == (200, {"worker_id": str(worker)})
    assert env.pin() == WorkerId(worker)
    assert env.client.get(env.url).json() == {"worker_id": str(worker)}

    cleared = env.client.put(env.url, json={"worker_id": None})

    assert (cleared.status_code, cleared.json()) == (200, {"worker_id": None})
    assert env.pin() is None
    assert env.client.get(env.url).json() == {"worker_id": None}
    assert [(e.operation, e.outcome) for e in env.recorder.events] == [
        (ops.SERVER_SET_WORKER, Outcome.SUCCESS),
        (ops.SERVER_SET_WORKER, Outcome.SUCCESS),
    ]


def test_a_member_without_the_admin_flag_is_refused_naming_worker_manage() -> None:
    pinned = WorkerId(uuid.uuid4())
    env = _Env(platform_admin=False, server=_server(pinned=pinned))

    read = env.client.get(env.url)
    write = env.client.put(env.url, json={"worker_id": None})

    for resp in (read, write):
        assert resp.status_code == 403
        assert resp.json()["permission"] == "worker:manage"
    assert env.pin() == pinned
    assert env.recorder.events == []


@pytest.mark.parametrize(
    ("server", "reason"),
    [
        (
            _server(
                desired=DesiredState.RUNNING,
                observed=ObservedState.RUNNING,
                assigned=WorkerId(uuid.uuid4()),
            ),
            "server_not_stopped",
        ),
        (_server(assigned=WorkerId(uuid.uuid4())), "server_assigned"),
        (_server(deletion_incomplete=True), "deletion_incomplete"),
    ],
    ids=["running", "stopped-still-assigned", "partly-deleted"],
)
def test_the_pin_changes_only_while_the_server_is_stopped_and_released(
    server: Server, reason: str
) -> None:
    env = _Env(platform_admin=True, server=server)

    resp = env.client.put(env.url, json={"worker_id": str(uuid.uuid4())})

    assert (resp.status_code, resp.json()["reason"]) == (409, reason)
    assert env.pin() is None
    # Each refusal is audited, as at every door that refuses the server for its
    # state (issue #5031).
    assert [(e.operation, e.outcome) for e in env.recorder.events] == [
        (ops.SERVER_SET_WORKER, Outcome.DENIED)
    ]
