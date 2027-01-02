"""Another community's server is not found while its lifecycle lock is held.

Every route whose use case takes the server's lifecycle lock checks the server's
community before it takes the lock. Checked after it, another community's id would
answer 409 ``server_busy`` and a DENIED audit row while another operation held the lock,
and 404 when the lock was free: the 409 would say that the id exists and is busy.
``test_lifecycle_endpoints.py`` pins the start. A PATCH checks ``server:update`` before
the lock too.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import tarfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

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
    get_assign_resource_pack,
    get_audit_recorder,
    get_create_backup,
    get_current_user,
    get_delete_backup,
    get_delete_file,
    get_delete_server,
    get_make_dir,
    get_membership_visibility,
    get_permission_checker,
    get_remove_plugin,
    get_rename_file,
    get_restore_backup,
    get_rollback_file,
    get_set_plugin_side,
    get_toggle_plugin,
    get_unassign_resource_pack,
    get_update_server,
    get_upload_backup,
    get_upload_file,
    get_write_file,
)
from mc_server_dashboard_api.servers.adapters.store_capacity import (
    UnmeasuredStoreCapacity,
)
from mc_server_dashboard_api.servers.application.backups import (
    CreateBackup,
    DeleteBackup,
    RestoreBackup,
    UploadBackup,
)
from mc_server_dashboard_api.servers.application.files import (
    DeleteFile,
    MakeDir,
    RenameFile,
    RollbackFile,
    UploadFile,
    WriteFile,
)
from mc_server_dashboard_api.servers.application.manage_server import (
    DeleteServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.application.plugins import (
    RemovePlugin,
    SetPluginSide,
    TogglePlugin,
)
from mc_server_dashboard_api.servers.application.resource_packs import (
    AssignResourcePack,
    UnassignResourcePack,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    SnapshotServer,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ServerBusyError
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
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
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakePluginCacheStore,
    FakeUnitOfWork,
)
from tests.store_ownership import FakeStoreOwnership

_NOW = dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.timezone.utc)


class _Member(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return True


class _Allow(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return True


class _Deny(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return False


class _HeldLifecycleLock(LifecycleLock):
    """A lock another operation holds past the acquire budget."""

    def hold(
        self, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[HeldLifecycleLock]:
        raise ServerBusyError(str(server_id.value))


def _backup_archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="server.properties")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"k=v"))
    return buf.getvalue()


@dataclass(frozen=True)
class _Route:
    """A route, the use case behind it, and a request that reaches its lock."""

    dependency: Callable[..., object]
    use_case: Callable[[FakeUnitOfWork, LifecycleLock], object]
    method: str
    path: str
    request: dict[str, Any] = field(default_factory=dict)


_ROUTES: dict[str, _Route] = {
    "file-write": _Route(
        get_write_file,
        lambda uow, lock: WriteFile(
            uow=uow,
            control_plane=FakeControlPlane(),
            file_store=FakeFileStore(),
            lifecycle_lock=lock,
        ),
        "PUT",
        "/files",
        {"params": {"path": "server.properties"}, "json": {"content_base64": ""}},
    ),
    "file-rollback": _Route(
        get_rollback_file,
        lambda uow, lock: RollbackFile(
            uow=uow, file_store=FakeFileStore(), lifecycle_lock=lock
        ),
        "POST",
        "/files/rollback",
        {"params": {"path": "server.properties"}, "json": {"version_id": "v1"}},
    ),
    "file-upload": _Route(
        get_upload_file,
        lambda uow, lock: UploadFile(
            uow=uow, file_store=FakeFileStore(), lifecycle_lock=lock
        ),
        "POST",
        "/files/upload",
        {"files": {"file": ("notes.txt", b"x", "text/plain")}},
    ),
    "file-rename": _Route(
        get_rename_file,
        lambda uow, lock: RenameFile(
            uow=uow, file_store=FakeFileStore(), lifecycle_lock=lock
        ),
        "POST",
        "/files/rename",
        {"json": {"from": "a.txt", "to": "b.txt"}},
    ),
    "file-delete": _Route(
        get_delete_file,
        lambda uow, lock: DeleteFile(
            uow=uow, file_store=FakeFileStore(), lifecycle_lock=lock
        ),
        "DELETE",
        "/files",
        {"params": {"path": "a.txt"}},
    ),
    "file-mkdir": _Route(
        get_make_dir,
        lambda uow, lock: MakeDir(
            uow=uow, file_store=FakeFileStore(), lifecycle_lock=lock
        ),
        "POST",
        "/files/directories",
        {"params": {"path": "world2"}},
    ),
    "backup-create": _Route(
        get_create_backup,
        lambda uow, lock: CreateBackup(
            uow=uow,
            backup_store=FakeBackupArchiveStore(),
            snapshot_server=SnapshotServer(uow=uow, control_plane=FakeControlPlane()),
            clock=FakeClock(_NOW),
            store_capacity=UnmeasuredStoreCapacity(),
            lifecycle_lock=lock,
        ),
        "POST",
        "/backups",
    ),
    "backup-restore": _Route(
        get_restore_backup,
        lambda uow, lock: RestoreBackup(
            uow=uow,
            backup_store=FakeBackupArchiveStore(),
            ownership=FakeStoreOwnership(),
            lifecycle_lock=lock,
        ),
        "POST",
        f"/backups/{uuid.uuid4()}/restore",
    ),
    "backup-delete": _Route(
        get_delete_backup,
        lambda uow, lock: DeleteBackup(
            uow=uow, backup_store=FakeBackupArchiveStore(), lifecycle_lock=lock
        ),
        "DELETE",
        f"/backups/{uuid.uuid4()}",
    ),
    "backup-upload": _Route(
        get_upload_backup,
        lambda uow, lock: UploadBackup(
            uow=uow,
            backup_store=FakeBackupArchiveStore(),
            clock=FakeClock(_NOW),
            lifecycle_lock=lock,
        ),
        "POST",
        "/backups/upload",
        {"files": {"file": ("backup.tar.gz", _backup_archive(), "application/gzip")}},
    ),
    "plugin-remove": _Route(
        get_remove_plugin,
        lambda uow, lock: RemovePlugin(
            uow=uow,
            file_store=FakeFileStore(),
            clock=FakeClock(_NOW),
            lifecycle_lock=lock,
        ),
        "DELETE",
        f"/plugins/{uuid.uuid4()}",
    ),
    "plugin-enable": _Route(
        get_toggle_plugin,
        lambda uow, lock: TogglePlugin(
            uow=uow,
            file_store=FakeFileStore(),
            cache=FakePluginCacheStore(),
            clock=FakeClock(_NOW),
            lifecycle_lock=lock,
        ),
        "POST",
        f"/plugins/{uuid.uuid4()}/enable",
    ),
    "plugin-side": _Route(
        get_set_plugin_side,
        lambda uow, lock: SetPluginSide(
            uow=uow,
            file_store=FakeFileStore(),
            cache=FakePluginCacheStore(),
            clock=FakeClock(_NOW),
            lifecycle_lock=lock,
        ),
        "POST",
        f"/plugins/{uuid.uuid4()}/side",
        {"json": {"side": "server"}},
    ),
    "server-update": _Route(
        get_update_server,
        lambda uow, lock: UpdateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25664),
            lifecycle_lock=lock,
        ),
        "PATCH",
        "",
        {"json": {"name": "renamed"}},
    ),
    "server-delete": _Route(
        get_delete_server,
        lambda uow, lock: DeleteServer(
            uow=uow,
            backup_store=FakeBackupArchiveStore(),
            ownership=FakeStoreOwnership(),
            lifecycle_lock=lock,
        ),
        "DELETE",
        "",
    ),
    "resource-pack-assign": _Route(
        get_assign_resource_pack,
        lambda uow, lock: AssignResourcePack(
            uow=uow,
            file_store=FakeFileStore(),
            clock=FakeClock(_NOW),
            lifecycle_lock=lock,
        ),
        "POST",
        "/resource-pack",
        {"json": {"resource_pack_id": str(uuid.uuid4())}},
    ),
    "resource-pack-unassign": _Route(
        get_unassign_resource_pack,
        lambda uow, lock: UnassignResourcePack(
            uow=uow, file_store=FakeFileStore(), lifecycle_lock=lock
        ),
        "DELETE",
        "/resource-pack",
    ),
}


def _server(community_id: uuid.UUID) -> Server:
    return Server(
        id=ServerId(uuid.uuid4()),
        community_id=ServersCommunityId(community_id),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.PAPER,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


@pytest.mark.parametrize("route", list(_ROUTES.values()), ids=list(_ROUTES))
def test_another_communitys_server_is_404_unaudited_while_its_lock_is_held(
    shared_app: FastAPI, route: _Route
) -> None:
    server = _server(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    use_case = route.use_case(uow, _HeldLifecycleLock())
    recorder = RecordingAuditRecorder()
    overrides = shared_app.dependency_overrides
    overrides[get_current_user] = lambda: make_user()
    overrides[get_membership_visibility] = lambda: _Member()
    overrides[get_permission_checker] = lambda: _Allow()
    overrides[get_audit_recorder] = lambda: recorder
    overrides[route.dependency] = lambda: use_case
    client = enter_client(TestClient(shared_app))

    resp = client.request(
        route.method,
        f"/api/communities/{uuid.uuid4()}/servers/{server.id.value}{route.path}",
        **route.request,
    )

    assert resp.status_code == 404
    assert resp.json()["reason"] == "not_found"
    assert recorder.events == []


def test_a_patch_without_server_update_is_403_while_the_lock_is_held(
    shared_app: FastAPI,
) -> None:
    """A PATCH checks ``server:update`` before it takes the lock.

    Checked inside it, a member without the permission would wait out the acquire budget
    and get 409 ``server_busy`` while another operation held the lock, and 403 when the
    lock was free: the 409 would say that the server is busy.
    """
    community_id = uuid.uuid4()
    server = _server(community_id)
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    use_case = _ROUTES["server-update"].use_case(uow, _HeldLifecycleLock())
    overrides = shared_app.dependency_overrides
    overrides[get_current_user] = lambda: make_user()
    overrides[get_membership_visibility] = lambda: _Member()
    overrides[get_permission_checker] = lambda: _Deny()
    overrides[get_audit_recorder] = lambda: RecordingAuditRecorder()
    overrides[get_update_server] = lambda: use_case
    client = enter_client(TestClient(shared_app))

    resp = client.patch(
        f"/api/communities/{community_id}/servers/{server.id.value}",
        json={"name": "renamed"},
    )

    assert resp.status_code == 403
    assert resp.json()["permission"] == "server:update"
