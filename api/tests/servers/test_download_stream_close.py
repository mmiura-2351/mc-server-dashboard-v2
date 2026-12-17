"""Backup, resource-pack and export downloads hold nothing once over (#3318).

Each test calls the route handler itself, with the real use case over the real
seam and the real object store adapters on the in-memory S3 stub, and then runs
the response it returns against the ASGI ``receive`` / ``send`` of the case. So
what is pinned is the route's own composition, closing response included, and
not a hand-built one.

What must hold the moment the response returns: no reader lease and no store
client is still open behind it. The cases are the four ways a download ends:
the body runs out, the client goes away after a chunk (the response stops at a
``yield``), it goes away before the first body chunk, and it goes away while a
read is pending (the cancellation lands inside the read).

The last test is the route that ends before there is a response: its audit write
raises or is cancelled, with the stream already begun (#4263).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Callable

import pytest
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import Message

from mc_server_dashboard_api.audit.domain.events import AuditEvent
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.domain.permission_checker import (
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    Permission,
    ResourceRef,
    UserId,
)
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.resource_pack_store import (
    ObjectResourcePackStore,
)
from mc_server_dashboard_api.servers.api import backups as backups_api
from mc_server_dashboard_api.servers.api import resource_packs as resource_packs_api
from mc_server_dashboard_api.servers.api import servers as servers_api
from mc_server_dashboard_api.servers.application.backups import DownloadBackup
from mc_server_dashboard_api.servers.application.export_import import ExportServer
from mc_server_dashboard_api.servers.application.resource_packs import (
    DownloadResourcePack,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.identity.fakes import make_user
from tests.servers.fakes import FakeClock, FakeUnitOfWork
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Faults, faulty_s3_factory
from tests.storage.helpers import stream_of, tar_stream

_NOW = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
_BYTES = bytes(range(256)) * 16

# The ASGI 2.4 path: a failed send raises in the response. Below 2.4, Starlette
# watches for the disconnect itself and cancels the streaming task through a
# cancel scope.
_ASGI_2_3 = {"type": "http", "asgi": {"spec_version": "2.3"}}
_ASGI_2_4 = {"type": "http", "asgi": {"spec_version": "2.4"}}


class _Rig:
    """One at-rest server, a backup of it and a resource pack, on one stub store."""

    def __init__(self) -> None:
        self.faults = Faults()
        factory = faulty_s3_factory(FakeS3Store(), self.faults)
        self.storage = ObjectStorage(factory)
        self.packs = ObjectResourcePackStore(factory)
        self.uow = FakeUnitOfWork()
        self.recorder: AuditRecorder = RecordingAuditRecorder()
        self.community = CommunityId(uuid.uuid4())
        self.server = Server(
            id=ServerId.new(),
            community_id=self.community,
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.VANILLA,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
        self.uow.servers.seed(self.server)

    @property
    def storage_scope(self) -> tuple[StorageCommunityId, StorageServerId]:
        return (
            StorageCommunityId(self.community.value),
            StorageServerId(self.server.id.value),
        )

    def holds_nothing(self) -> bool:
        return self.storage._leases == {} and self.faults.open_clients == 0


def _request() -> Request:
    return Request(
        {"type": "http", "method": "GET", "headers": [], "query_string": b""}
    )


_AUTHORIZED = AuthUser(user_id=UserId(uuid.uuid4()))


class _Allowed(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return True


# Builds the download on a rig: returns the call of its route handler, and the
# keys of the object bodies its body is read from.
_Route = Callable[[], Awaitable[Response]]
_Download = Callable[[_Rig], Awaitable[tuple[_Route, Callable[[str], bool]]]]


async def _backup(rig: _Rig) -> tuple[_Route, Callable[[str], bool]]:
    key = await rig.storage.put_backup(*rig.storage_scope, stream_of(_BYTES))
    backup = Backup(
        id=BackupId(uuid.uuid4()),
        server_id=rig.server.id,
        storage_ref=key.value,
        size_bytes=len(_BYTES),
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=_NOW,
    )
    rig.uow.backups.seed(backup)
    use_case = DownloadBackup(
        uow=rig.uow, backup_store=StorageBackupStoreAdapter(storage=rig.storage)
    )

    def _route() -> Awaitable[Response]:
        return backups_api.download_backup(
            request=_request(),
            community_id=rig.community.value,
            server_id=rig.server.id.value,
            backup_id=backup.id.value,
            authorized=_AUTHORIZED,
            use_case=use_case,
            recorder=rig.recorder,
        )

    return _route, lambda key: "/backups/" in key


async def _pack(rig: _Rig) -> ResourcePack:
    pack = ResourcePack(
        id=ResourcePackId.new(),
        filename="pack.zip",
        display_name="Pack",
        description=None,
        sha1_hash="abc123",
        sha256_hash="def456",
        size_bytes=len(_BYTES),
        uploaded_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    await rig.packs.put(pack.id, pack.filename, stream_of(_BYTES))
    rig.uow.resource_packs.packs[pack.id] = pack
    return pack


async def _resource_pack(rig: _Rig) -> tuple[_Route, Callable[[str], bool]]:
    pack = await _pack(rig)
    use_case = DownloadResourcePack(uow=rig.uow, store=rig.packs)

    def _route() -> Awaitable[Response]:
        return resource_packs_api.download_resource_pack(
            request=_request(),
            resource_pack_id=pack.id.value,
            user=make_user(),
            use_case=use_case,
            recorder=rig.recorder,
        )

    return _route, lambda key: key.startswith("resource-packs/")


async def _public_resource_pack(rig: _Rig) -> tuple[_Route, Callable[[str], bool]]:
    pack = await _pack(rig)
    use_case = DownloadResourcePack(uow=rig.uow, store=rig.packs)

    def _route() -> Awaitable[Response]:
        return resource_packs_api.public_download_resource_pack(
            request=_request(),
            resource_pack_id=pack.id.value,
            filename=pack.filename,
            use_case=use_case,
        )

    return _route, lambda key: key.startswith("resource-packs/")


async def _export(rig: _Rig) -> tuple[_Route, Callable[[str], bool]]:
    handle = await rig.storage.begin_snapshot(*rig.storage_scope)
    await rig.storage.write_snapshot(
        handle,
        tar_stream({"server.properties": b"motd=hi\n", "world/level.dat": _BYTES}),
    )
    await rig.storage.commit_snapshot(handle)
    use_case = ExportServer(
        uow=rig.uow,
        clock=FakeClock(_NOW),
        file_store=StorageFileStoreAdapter(storage=rig.storage),
    )

    def _route() -> Awaitable[Response]:
        return servers_api.export_server(
            request=_request(),
            community_id=rig.community.value,
            server_id=rig.server.id.value,
            authorized=_AUTHORIZED,
            use_case=use_case,
            checker=_Allowed(),
            recorder=RecordingAuditRecorder(),
        )

    # The working set's file bodies only; the pointer and marker reads answer.
    return _route, lambda key: "/snapshots/" in key


_DOWNLOADS = pytest.mark.parametrize(
    "download",
    [_backup, _resource_pack, _public_resource_pack, _export],
    ids=lambda download: download.__name__.lstrip("_"),
)


async def _never() -> None:
    await asyncio.Event().wait()


async def _disconnected() -> Message:
    return {"type": "http.disconnect"}


@_DOWNLOADS
async def test_a_completed_download_holds_nothing(download: _Download) -> None:
    rig = _Rig()
    route, _ = await download(rig)
    response = await route()
    ended = False

    async def _send(message: Message) -> None:
        nonlocal ended
        if message["type"] == "http.response.body" and not message["more_body"]:
            ended = True

    await response(_ASGI_2_4, _disconnected, _send)

    assert ended
    assert rig.holds_nothing()


@_DOWNLOADS
async def test_a_download_whose_client_goes_after_a_chunk_holds_nothing(
    download: _Download,
) -> None:
    """Starlette stops at the failed send and leaves the body suspended at a
    ``yield``: only a close that reaches every layer releases what it holds."""

    rig = _Rig()
    route, _ = await download(rig)
    response = await route()

    async def _send(message: Message) -> None:
        if message["type"] == "http.response.body":
            raise OSError("client went away")

    with pytest.raises(ClientDisconnect):
        await response(_ASGI_2_4, _disconnected, _send)

    assert rig.holds_nothing()


@_DOWNLOADS
@pytest.mark.parametrize("asgi", ["2.3", "2.4"])
async def test_a_download_disconnected_before_its_first_body_chunk_holds_nothing(
    download: _Download, asgi: str
) -> None:
    """On ASGI 2.4 the header send fails; below it the disconnect cancels a
    header send still in flight. Either way the response never iterates a body
    the route may already have begun."""

    rig = _Rig()
    route, _ = await download(rig)
    response = await route()

    async def _send(message: Message) -> None:
        if asgi == "2.4":
            raise OSError("client went away")
        await _never()

    if asgi == "2.4":
        with pytest.raises(ClientDisconnect):
            await response(_ASGI_2_4, _disconnected, _send)
    else:
        await response(_ASGI_2_3, _disconnected, _send)

    assert rig.holds_nothing()


def _disconnect_once_stalled(rig: _Rig) -> Callable[[], Awaitable[Message]]:
    async def _receive() -> Message:
        await rig.faults.stalled.wait()
        # Let the response reach the read that will never answer.
        for _ in range(5):
            await asyncio.sleep(0)
        return {"type": "http.disconnect"}

    return _receive


async def _sent(message: Message) -> None:
    return None


@_DOWNLOADS
async def test_a_download_disconnected_during_a_pending_read_holds_nothing(
    download: _Download,
) -> None:
    """The cancellation is thrown INTO the pending read, and the streams unwind
    there, inside a scope that cancels every further ``await``. Releasing the
    store's client awaits (the stub's exit yields to the loop, as a real client's
    does), so the release has to be shielded or it is abandoned halfway."""

    rig = _Rig()
    route, body_key = await download(rig)
    rig.faults.stall_body = body_key
    response = await route()

    await response(_ASGI_2_3, _disconnect_once_stalled(rig), _sent)

    assert rig.holds_nothing()


@_DOWNLOADS
async def test_a_release_that_never_completes_is_abandoned_within_the_budget(
    download: _Download,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The disconnect lands during a pending read, and the client that read holds
    never finishes its exit. The shield that keeps the release running past the
    cancellation must not keep the response task waiting on it for good: past the
    cleanup budget the release is abandoned, with a warning, and the response
    returns. Everything else is still released."""

    monkeypatch.setattr(
        "mc_server_dashboard_api.shielded_cleanup.CLEANUP_BUDGET_S", 0.05
    )
    rig = _Rig()
    route, body_key = await download(rig)
    rig.faults.stall_body = body_key
    response = await route()
    stalled = _disconnect_once_stalled(rig)

    async def _receive() -> Message:
        message = await stalled()
        rig.faults.exits_hang = True
        return message

    with caplog.at_level(logging.WARNING, "mc_server_dashboard_api.shielded_cleanup"):
        task = asyncio.ensure_future(response(_ASGI_2_3, _receive, _sent))
        done, _ = await asyncio.wait({task}, timeout=5)
        # A shield with no budget is waiting still, and nothing from outside can
        # cancel through it: let the release go, so the test ends either way.
        rig.faults.exits_released.set()
        await task

    assert task in done
    assert rig.storage._leases == {}
    assert any(
        "S3 client exit" in record.getMessage() and record.levelno == logging.WARNING
        for record in caplog.records
    )


class _UnfinishedAudit(AuditRecorder):
    """An audit write that raises, or one that is still running when cancelled."""

    def __init__(self, *, raises: bool) -> None:
        self._raises = raises
        self.begun = asyncio.Event()

    async def record(self, event: AuditEvent) -> None:
        self.begun.set()
        if self._raises:
            raise RuntimeError("audit store down")
        await _never()


@pytest.mark.parametrize(
    "download",
    [_backup, _resource_pack],
    ids=lambda download: download.__name__.lstrip("_"),
)
@pytest.mark.parametrize("ending", ["raises", "cancelled"])
async def test_a_download_whose_audit_write_does_not_finish_holds_nothing(
    download: _Download, ending: str
) -> None:
    """No response will consume the stream the route has begun, so the route
    closes it. The task keeps the exception, and with it the route's frame and
    the stream: nothing here is released by a garbage collection."""

    rig = _Rig()
    rig.recorder = audit = _UnfinishedAudit(raises=ending == "raises")
    route, _ = await download(rig)

    task = asyncio.ensure_future(route())
    await audit.begun.wait()
    if ending == "cancelled":
        task.cancel()
    await asyncio.wait({task})

    assert rig.holds_nothing()
    assert task.cancelled() == (ending == "cancelled")
    if ending == "raises":
        assert isinstance(task.exception(), RuntimeError)
