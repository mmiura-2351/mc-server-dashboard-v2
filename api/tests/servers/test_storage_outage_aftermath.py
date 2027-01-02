"""What a store outage leaves behind a use case, and what a repeat then does.

The seam-level aftermath is pinned in ``test_file_store_storage_unavailable.py``.
These tests add the half a route's status depends on that the seam cannot show:
what the USE CASE had already committed when the outage struck, and what the
same request answers when it is sent again. Each drives the real use case over
the real seam and the real :class:`ObjectStorage` (in-memory S3 stub, outage
injected at a chosen call); only the database is a fake.

- Where the repeat completes the operation, the route answers 503
  ``storage_unavailable``: file write / upload / archive extract, a start's EULA
  read and ``accept_eula`` write, a resource pack assign's properties read and an
  unassign's read and write, and every plugin route (below).
- Where it does not, because the mutation already landed, the repeat answers a 404 or
  a 409 that shows what stands, and the route answers 503 too: file delete and rename.
- A plugin change's working-set step follows its commit. The working set is
  read back: a step that landed keeps the row and succeeds; one that did not, or
  whose read-back fails too, takes the row back out, so a repeat converges. An
  update's delete of its old file is taken back the same way. A removal deletes its
  jar before its row and reads the delete back too.
- A group attach or detach writes the server's player file after its commit,
  and that write is best-effort: the change succeeds, and the server's next
  start writes the file it owes.
- A snapshot commit that published and then answered an outage left its world
  at an advanced generation, so the next scheduled backup archives it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import functools
import hashlib
import io
import json
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from botocore.exceptions import ClientError
from starlette.types import Message

from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.http_streaming import ClosingStreamingResponse, started
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.plugin_cache_store import (
    ObjectPluginCacheStore,
)
from mc_server_dashboard_api.servers.adapters.store_capacity import (
    UnmeasuredStoreCapacity,
)
from mc_server_dashboard_api.servers.adapters.store_generation import (
    StorageGenerationReader,
)
from mc_server_dashboard_api.servers.application.backups import CreateBackup
from mc_server_dashboard_api.servers.application.catalog import (
    InstallFromCatalog,
    UpdatePlugin,
)
from mc_server_dashboard_api.servers.application.client_modpack import (
    DownloadClientModpack,
)
from mc_server_dashboard_api.servers.application.files import (
    DeleteFile,
    RenameFile,
    UploadFile,
)
from mc_server_dashboard_api.servers.application.groups import AttachGroup, DetachGroup
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.manage_server import UpdateServer
from mc_server_dashboard_api.servers.application.platform_properties import (
    pack_download_url,
)
from mc_server_dashboard_api.servers.application.plugins import (
    InstallPlugin,
    RemovePlugin,
    TogglePlugin,
)
from mc_server_dashboard_api.servers.application.resource_packs import (
    AssignResourcePack,
    UnassignResourcePack,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    SnapshotServer,
)
from mc_server_dashboard_api.servers.domain.backup import BackupSource
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileAlreadyExistsError,
    PluginCacheStorageUnavailableError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    Player,
    PlayerGroup,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackAssignment,
    ResourcePackId,
)
from mc_server_dashboard_api.servers.domain.server_properties import (
    RESOURCE_PACK_KEYS,
    read_values,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.errors import StorageUnavailableError
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers.fakes import (
    FakeCatalogProvider,
    FakeClock,
    FakeControlPlane,
    FakeJarProvisioner,
    FakeUnitOfWork,
)
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Faults, deletes_a_file, faulty_s3_factory
from tests.storage.helpers import tar_stream

_NOW = dt.datetime(2026, 10, 10, 12, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())
_PROPERTIES = b"motd=hi\nresource-pack=url\nresource-pack-sha1=sha\n"


def _pointer_rewrite(op: str, key: str) -> bool:
    """The last step of an in-place edit, after its mutation has landed: the
    pointer rewrite. The generation was bumped before the mutation."""

    return op == "put_object" and key.endswith("/current.json")


def _working_set_put(name: str) -> Any:
    """The step that replaces ``name`` in the live working set: one PUT of its
    bytes, or the multipart upload of a file such as an upload's spool."""

    return lambda op, key: (
        op in ("put_object", "upload_multipart")
        and "/snapshots/" in key
        and key.endswith("/" + name)
    )


def _cut_off_at_an_empty_folder() -> Callable[[str, str], bool]:
    """The store stops answering once the adapter has put the empty folder at a new
    file's path, before it deletes that folder and stores the file: what a kill there
    leaves (``_forget_removed_folder``)."""

    put = False

    def _fault(op: str, key: str) -> bool:
        nonlocal put
        cut_off = put
        put = put or (op == "put_object" and key.endswith("/"))
        return cut_off

    return _fault


class _Rig:
    """An at-rest server whose working set and jar cache sit on a faultable store."""

    def __init__(
        self,
        *,
        server_type: ServerType = ServerType.VANILLA,
        game_port: int | None = None,
    ) -> None:
        self.faults = Faults()
        self.backing = FakeS3Store()
        factory = faulty_s3_factory(self.backing, self.faults)
        self.storage = ObjectStorage(factory)
        self.files = StorageFileStoreAdapter(storage=self.storage)
        self.cache = ObjectPluginCacheStore(factory)
        self.uow = FakeUnitOfWork()
        self.server = Server(
            id=ServerId.new(),
            community_id=_COMMUNITY,
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=server_type,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
            game_port=game_port,
        )
        self.uow.servers.seed(self.server)

    @property
    def scope(self) -> dict[str, Any]:
        return {"community_id": _COMMUNITY, "server_id": self.server.id}

    async def seed(self, files: dict[str, bytes]) -> None:
        for rel_path, content in files.items():
            await self.files.write_file(
                **self.scope, rel_path=rel_path, content=content
            )

    async def read(self, rel_path: str) -> bytes:
        return await self.files.read_file(**self.scope, rel_path=rel_path)

    def keys_below(self, folder: str) -> list[str]:
        """What the store holds below ``folder`` of the working set, by path."""

        return sorted(
            key.partition("/" + folder + "/")[2]
            for key in self.backing.objects
            if "/snapshots/" in key and "/" + folder + "/" in key
        )

    async def generation(self) -> int:
        reader = StorageGenerationReader(
            storage=self.storage, uploads=SnapshotUploads()
        )
        return (await reader.current_stamp(**self.scope)).generation


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


async def test_archive_extract_interrupted_partway_is_finished_by_a_repeat() -> None:
    """An extract writes its members one by one, so an outage leaves the earlier
    ones in place. Repeating the upload rewrites every member with the same
    bytes, which is the state a first-time success would have left."""

    rig = _Rig()
    await rig.seed({"eula.txt": b"eula=true\n"})
    upload = UploadFile(uow=rig.uow, file_store=rig.files)
    archive = _zip({"a.txt": b"first", "b.txt": b"second"})
    rig.faults.when = _working_set_put("b.txt")

    async def _extract() -> None:
        await upload(
            **rig.scope,
            dir_path="config",
            filename="pack.zip",
            content=io.BytesIO(archive),
            extract=True,
        )

    with pytest.raises(ServerFileStorageUnavailableError):
        await _extract()

    rig.faults.clear()
    assert await rig.read("config/a.txt") == b"first"
    with pytest.raises(ServerFileNotFoundError):
        await rig.read("config/b.txt")

    await _extract()

    assert await rig.read("config/a.txt") == b"first"
    assert await rig.read("config/b.txt") == b"second"


async def test_delete_interrupted_after_its_mutation_answers_a_repeat_not_found() -> (
    None
):
    """The file is gone when the outage is reported, so the repeat is a 404 that
    shows what stands, and the generation stays where the interrupted delete
    bumped it before deleting."""

    rig = _Rig()
    await rig.seed({"notes.txt": b"x"})
    before = await rig.generation()
    delete = DeleteFile(uow=rig.uow, file_store=rig.files)
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await delete(**rig.scope, rel_path="notes.txt")

    rig.faults.clear()
    with pytest.raises(ServerFileNotFoundError):
        await delete(**rig.scope, rel_path="notes.txt")
    assert await rig.generation() == before + 1


async def test_rename_interrupted_after_its_copy_answers_a_repeat_conflict() -> None:
    """Both names exist when the outage is reported, and the repeat is refused as
    a never-clobber conflict that shows them, instead of finishing."""

    rig = _Rig()
    await rig.seed({"notes.txt": b"x"})
    rename = RenameFile(uow=rig.uow, file_store=rig.files)
    rig.faults.when = deletes_a_file

    with pytest.raises(ServerFileStorageUnavailableError):
        await rename(**rig.scope, from_path="notes.txt", to_path="renamed.txt")

    rig.faults.clear()
    with pytest.raises(FileAlreadyExistsError):
        await rename(**rig.scope, from_path="notes.txt", to_path="renamed.txt")


async def test_a_folder_rename_cut_off_at_a_new_files_empty_folder_is_finished_by_a_repeat() -> (  # noqa: E501
    None
):
    """Cut off there, the rename leaves the source whole and, below the new name, only
    the empty folder's key, which is no file's. The name stays free, so the repeat
    moves the folder."""

    rig = _Rig()
    await rig.seed({"data/a.txt": b"a"})
    rename = RenameFile(uow=rig.uow, file_store=rig.files)
    rig.faults.when = _cut_off_at_an_empty_folder()

    with pytest.raises(ServerFileStorageUnavailableError):
        await rename(**rig.scope, from_path="data", to_path="extra")

    rig.faults.clear()
    assert rig.keys_below("extra") == ["a.txt/"]

    await rename(**rig.scope, from_path="data", to_path="extra")

    assert await rig.read("extra/a.txt") == b"a"
    assert rig.keys_below("extra") == ["a.txt"]


async def test_an_extract_cut_off_at_a_new_folders_empty_folder_is_finished_by_a_repeat() -> (  # noqa: E501
    None
):
    """Cut off there, the extract leaves only the empty folder's key below the new
    folder. It is no file's, so every read finds no folder there, and the repeat
    writes the members."""

    rig = _Rig()
    await rig.seed({"eula.txt": b"eula=true\n"})
    upload = UploadFile(uow=rig.uow, file_store=rig.files)
    delete = DeleteFile(uow=rig.uow, file_store=rig.files)
    archive = _zip({"a.txt": b"first", "b.txt": b"second"})
    rig.faults.when = _cut_off_at_an_empty_folder()

    async def _extract() -> None:
        await upload(
            **rig.scope,
            dir_path="extra",
            filename="pack.zip",
            content=io.BytesIO(archive),
            extract=True,
        )

    with pytest.raises(ServerFileStorageUnavailableError):
        await _extract()

    rig.faults.clear()
    assert rig.keys_below("extra") == ["a.txt/"]
    root = await rig.files.list_dir(**rig.scope, rel_path=".")
    assert "extra" not in [entry.name for entry in root]
    assert not await rig.files.path_exists(**rig.scope, rel_path="extra")
    with pytest.raises(ServerFileNotFoundError):
        await rig.files.list_dir(**rig.scope, rel_path="extra")
    with pytest.raises(ServerFileNotFoundError):
        await delete(**rig.scope, rel_path="extra")

    await _extract()

    assert await rig.read("extra/a.txt") == b"first"
    assert await rig.read("extra/b.txt") == b"second"


def _start(rig: _Rig, control_plane: FakeControlPlane) -> StartServer:
    return StartServer(
        uow=rig.uow,
        control_plane=control_plane,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=StorageGenerationReader(
            storage=rig.storage, uploads=SnapshotUploads()
        ),
        file_store=rig.files,
    )


async def _assert_not_started(rig: _Rig, control_plane: FakeControlPlane) -> None:
    stored = await rig.uow.servers.get_by_id(rig.server.id)
    assert stored is not None
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id is None
    assert control_plane.dispatched == []


async def test_start_whose_eula_read_hits_an_outage_starts_nothing() -> None:
    rig = _Rig()
    await rig.seed({"eula.txt": b"eula=true\n"})
    control_plane = FakeControlPlane(place_to=WorkerId(uuid.uuid4()))
    rig.faults.always()

    with pytest.raises(ServerFileStorageUnavailableError):
        await _start(rig, control_plane)(**rig.scope)

    rig.faults.clear()
    await _assert_not_started(rig, control_plane)


async def test_start_whose_eula_write_hits_an_outage_is_finished_by_a_repeat() -> None:
    rig = _Rig()
    await rig.seed({"server.properties": b"motd=hi\n"})
    worker = WorkerId(uuid.uuid4())
    control_plane = FakeControlPlane(place_to=worker)
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _start(rig, control_plane)(**rig.scope, accept_eula=True)

    rig.faults.clear()
    await _assert_not_started(rig, control_plane)

    await _start(rig, control_plane)(**rig.scope, accept_eula=True)

    assert await rig.read("eula.txt") == b"eula=true\n"
    assert control_plane.dispatched[-1] == ("start", worker, rig.server.id)


def _seed_pack(rig: _Rig, *, sha1_hash: str = "abc123") -> ResourcePack:
    pack = ResourcePack(
        id=ResourcePackId.new(),
        filename="pack.zip",
        display_name="Pack",
        description=None,
        sha1_hash=sha1_hash,
        sha256_hash="def456",
        size_bytes=1234,
        uploaded_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    rig.uow.resource_packs.packs[pack.id] = pack
    return pack


async def _seed_assignment(rig: _Rig) -> None:
    pack = _seed_pack(rig)
    await rig.uow.resource_packs.add_assignment(
        ResourcePackAssignment(
            server_id=rig.server.id,
            resource_pack_id=pack.id,
            require_resource_pack=True,
            resource_pack_prompt=None,
            assigned_by=uuid.uuid4(),
            created_at=_NOW,
            updated_at=_NOW,
        )
    )


async def test_assign_whose_properties_read_hits_an_outage_assigns_nothing() -> None:
    rig = _Rig()
    await rig.seed({"server.properties": b"motd=hi\n"})
    pack = _seed_pack(rig)
    assign = AssignResourcePack(
        uow=rig.uow, file_store=rig.files, clock=FakeClock(_NOW)
    )
    rig.faults.always()

    with pytest.raises(ServerFileStorageUnavailableError):
        await assign(
            **rig.scope,
            resource_pack_id=pack.id,
            require_resource_pack=False,
            resource_pack_prompt=None,
            assigned_by=uuid.uuid4(),
            public_base_url="https://example.com",
        )

    rig.faults.clear()
    assert await rig.uow.resource_packs.get_assignment_by_server(rig.server.id) is None
    assert await rig.read("server.properties") == b"motd=hi\n"


async def test_unassign_whose_properties_read_hits_an_outage_keeps_the_row() -> None:
    rig = _Rig()
    await rig.seed({"server.properties": _PROPERTIES})
    await _seed_assignment(rig)
    unassign = UnassignResourcePack(uow=rig.uow, file_store=rig.files)
    rig.faults.always()

    with pytest.raises(ServerFileStorageUnavailableError):
        await unassign(**rig.scope)

    rig.faults.clear()
    assert await rig.uow.resource_packs.get_assignment_by_server(rig.server.id)
    assert await rig.read("server.properties") == _PROPERTIES


async def test_unassign_whose_write_hits_an_outage_is_finished_by_a_repeat() -> None:
    """The file is rewritten before the row is deleted, so an outage on the write
    leaves the assignment standing — with the file possibly already cleared — and
    unassigning again clears the same keys and then removes the row."""

    rig = _Rig()
    await rig.seed({"server.properties": _PROPERTIES})
    await _seed_assignment(rig)
    unassign = UnassignResourcePack(uow=rig.uow, file_store=rig.files)
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await unassign(**rig.scope)

    rig.faults.clear()
    assert await rig.uow.resource_packs.get_assignment_by_server(rig.server.id)

    await unassign(**rig.scope)

    assert await rig.uow.resource_packs.get_assignment_by_server(rig.server.id) is None
    assert b"resource-pack=url" not in await rig.read("server.properties")


async def test_a_start_after_an_assign_whose_write_failed_seeds_its_pack_keys() -> None:
    """The assign commits the row naming B before it writes ``server.properties``,
    so a write that does not land leaves the file with A's keys. The next start's
    seed carries every pack key as B's row sets it, which the Worker writes over
    the file's."""

    base = "https://example.com"
    rig = _Rig(game_port=25565)
    await rig.seed({"server.properties": b"motd=hi\n", "eula.txt": b"eula=true\n"})
    old = _seed_pack(rig, sha1_hash="a" * 40)
    new = _seed_pack(rig, sha1_hash="b" * 40)
    assign = AssignResourcePack(
        uow=rig.uow, file_store=rig.files, clock=FakeClock(_NOW)
    )

    async def _assign(pack: ResourcePack, *, require: bool, prompt: str) -> None:
        await assign(
            **rig.scope,
            resource_pack_id=pack.id,
            require_resource_pack=require,
            resource_pack_prompt=prompt,
            assigned_by=uuid.uuid4(),
            public_base_url=base,
        )

    await _assign(old, require=False, prompt="Old")
    rig.faults.when = _working_set_put("server.properties")
    with pytest.raises(WorkingSetSeedFailedError):
        await _assign(new, require=True, prompt="New")
    rig.faults.clear()
    assert read_values(await rig.read("server.properties"), utf8=True)[
        "resource-pack-sha1"
    ] == ("a" * 40)
    control_plane = FakeControlPlane(place_to=WorkerId(uuid.uuid4()))

    await dataclasses.replace(_start(rig, control_plane), public_base_url=base)(
        **rig.scope
    )

    seed = read_values(control_plane.start_server_properties_seed, utf8=True)
    assert {key: seed.get(key) for key in sorted(RESOURCE_PACK_KEYS)} == {
        "require-resource-pack": "true",
        "resource-pack": pack_download_url(base, new.id, new.filename),
        "resource-pack-prompt": '"New"',
        "resource-pack-sha1": "b" * 40,
    }


def _install(rig: _Rig) -> InstallPlugin:
    return InstallPlugin(
        uow=rig.uow, file_store=rig.files, cache=rig.cache, clock=FakeClock(_NOW)
    )


async def _install_mod(rig: _Rig) -> Any:
    return await _install(rig)(
        **rig.scope,
        filename="mod.jar",
        display_name="Mod",
        content=io.BytesIO(b"jar-bytes"),
    )


async def test_install_whose_cache_ingest_hits_an_outage_is_finished_by_a_repeat() -> (
    None
):
    """The jar is ingested into the cache before the plugin row is added, so an
    outage there commits nothing and the repeat installs normally."""

    rig = _Rig(server_type=ServerType.FABRIC)
    await rig.seed({"eula.txt": b"eula=true\n"})
    rig.faults.when = lambda op, key: key.startswith("plugin-cache/")

    with pytest.raises(PluginCacheStorageUnavailableError):
        await _install_mod(rig)

    rig.faults.clear()
    assert await rig.uow.plugins.list_for_server(rig.server.id) == []

    plugin = await _install_mod(rig)

    assert await rig.read(plugin.rel_path) == b"jar-bytes"


async def test_install_whose_working_set_write_hits_an_outage_can_be_repeated() -> None:
    """The jar is written after the row commits, and the failed write takes the
    row back out, so no row is left without its jar and the repeat installs
    normally."""

    rig = _Rig(server_type=ServerType.FABRIC)
    await rig.seed({"eula.txt": b"eula=true\n"})
    rig.faults.when = _working_set_put("mod.jar")

    with pytest.raises(ServerFileStorageUnavailableError):
        await _install_mod(rig)

    rig.faults.clear()
    assert await rig.uow.plugins.list_for_server(rig.server.id) == []

    plugin = await _install_mod(rig)

    assert await rig.read(plugin.rel_path) == b"jar-bytes"


def _jar_delete(op: str, key: str) -> bool:
    """The delete of ``mods/mod.jar`` from the live working set."""

    return op == "delete_object" and key.endswith("/mods/mod.jar")


@pytest.mark.parametrize(
    ("fault", "landed"),
    [
        pytest.param(("when", _jar_delete), False, id="delete-refused"),
        # The read-back fails too, so the removal cannot tell the jar is gone.
        pytest.param(("when", lambda op, key: True), False, id="store-down"),
        pytest.param(("lose_response", _jar_delete), True, id="delete-answer-lost"),
    ],
)
async def test_remove_whose_working_set_delete_hits_an_outage_converges(
    fault: tuple[str, Any], landed: bool
) -> None:
    """The jar is deleted before the row, and an outage there is read back. A delete
    that landed finishes the removal. One that did not, or whose read-back fails too,
    leaves the row, and the jar unless the delete landed, and the repeat removes
    both."""

    rig = _Rig(server_type=ServerType.FABRIC)
    await rig.seed({"eula.txt": b"eula=true\n"})
    plugin = await _install_mod(rig)
    remove = RemovePlugin(uow=rig.uow, file_store=rig.files, clock=FakeClock(_NOW))
    setattr(rig.faults, *fault)

    if landed:
        await remove(**rig.scope, plugin_id=plugin.id)
    else:
        with pytest.raises(ServerFileStorageUnavailableError):
            await remove(**rig.scope, plugin_id=plugin.id)
        rig.faults.clear()
        assert await rig.uow.plugins.list_for_server(rig.server.id) == [plugin]
        assert await rig.read(plugin.rel_path) == b"jar-bytes"

        await remove(**rig.scope, plugin_id=plugin.id)

    rig.faults.clear()
    assert await rig.uow.plugins.list_for_server(rig.server.id) == []
    assert not await rig.files.path_exists(**rig.scope, rel_path=plugin.rel_path)


_JAR = b"jar-bytes"
_V1 = b"jar-v1"
_V2 = b"jar-v2"

_Act = Callable[[], Awaitable[object]]


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _catalog_version(version_id: str, filename: str, content: bytes) -> CatalogVersion:
    return CatalogVersion(
        version_id=version_id,
        version_number=version_id,
        name=version_id,
        game_versions=["1.21.1"],
        loaders=["fabric"],
        files=[
            CatalogFile(
                url=f"https://cdn.example/{version_id}/{filename}",
                filename=filename,
                size=len(content),
                sha512=hashlib.sha512(content).hexdigest(),
                primary=True,
            )
        ],
        date_published="2026-10-10T12:00:00Z",
    )


async def _arrange_install(rig: _Rig) -> _Act:
    return lambda: _install_mod(rig)


async def _arrange_toggle(rig: _Rig, *, enable: bool) -> _Act:
    plugin = await _install_mod(rig)
    toggle = TogglePlugin(
        uow=rig.uow, file_store=rig.files, cache=rig.cache, clock=FakeClock(_NOW)
    )
    if enable:
        await toggle(**rig.scope, plugin_id=plugin.id, enable=False)
    return lambda: toggle(**rig.scope, plugin_id=plugin.id, enable=enable)


async def _arrange_update(rig: _Rig, *, to: str) -> _Act:
    """``mods/mod.jar`` installed from the catalog at ``v1``; the act updates it
    to ``v2``, whose file is named ``to``."""

    catalog = FakeCatalogProvider()
    versions = [_catalog_version("v1", "mod.jar", _V1), _catalog_version("v2", to, _V2)]
    catalog.seed_project(
        CatalogProject(
            project_id="proj-1",
            slug="mod",
            title="Mod",
            description="",
            body="",
            author=None,
            icon_url=None,
            downloads=0,
            categories=[],
            game_versions=["1.21.1"],
            loaders=["fabric"],
        ),
        versions,
    )
    for version, content in zip(versions, (_V1, _V2), strict=True):
        catalog.seed_file(version.files[0].url, content)
    deps: dict[str, Any] = {
        "uow": rig.uow,
        "catalog": catalog,
        "file_store": rig.files,
        "cache": rig.cache,
        "clock": FakeClock(_NOW),
    }
    plugin = await InstallFromCatalog(**deps)(
        **rig.scope, project_id="proj-1", version_id="v1"
    )
    update = UpdatePlugin(**deps)
    return lambda: update(**rig.scope, plugin_id=plugin.id, version_id="v2")


async def _mods(rig: _Rig) -> dict[str, bytes]:
    entries = await rig.files.list_dir(**rig.scope, rel_path="mods")
    return {entry.name: await rig.read(f"mods/{entry.name}") for entry in entries}


@pytest.mark.parametrize(
    ("arrange", "fault", "answered", "row", "files"),
    [
        pytest.param(
            _arrange_install,
            ("when", _pointer_rewrite),
            True,
            ("mods/mod.jar", True, _JAR),
            {"mod.jar": _JAR},
            id="install-pointer-rewrite",
        ),
        pytest.param(
            _arrange_install,
            ("lose_response", _working_set_put("mod.jar")),
            True,
            ("mods/mod.jar", True, _JAR),
            {"mod.jar": _JAR},
            id="install-put-answer-lost",
        ),
        pytest.param(
            functools.partial(_arrange_toggle, enable=False),
            ("when", _pointer_rewrite),
            True,
            ("mods/mod.jar.disabled", False, _JAR),
            {"mod.jar.disabled": _JAR},
            id="disable-pointer-rewrite",
        ),
        pytest.param(
            functools.partial(_arrange_toggle, enable=True),
            (
                "when",
                lambda op, key: op == "delete_object" and key.endswith(".disabled"),
            ),
            True,
            ("mods/mod.jar", True, _JAR),
            # The rename stopped between its copy and its delete. The server
            # loads the clean name; the ``.disabled`` copy is inert.
            {"mod.jar": _JAR, "mod.jar.disabled": _JAR},
            id="enable-delete-after-copy",
        ),
        pytest.param(
            functools.partial(_arrange_update, to="mod-2.jar"),
            ("lose_response", _working_set_put("mod-2.jar")),
            True,
            ("mods/mod-2.jar", True, _V2),
            {"mod-2.jar": _V2},
            id="update-new-name-put-answer-lost",
        ),
        pytest.param(
            # The name the update writes is already there, holding the old
            # version: only the bytes tell that the write did not land.
            functools.partial(_arrange_update, to="mod.jar"),
            ("when", _working_set_put("mod.jar")),
            False,
            ("mods/mod.jar", True, _V1),
            {"mod.jar": _V1},
            id="update-same-name-put-refused",
        ),
    ],
)
async def test_a_plugin_change_whose_store_step_answers_an_outage_leaves_row_and_files_agreeing(  # noqa: E501
    arrange: Callable[[_Rig], Awaitable[_Act]],
    fault: tuple[str, Any],
    answered: bool,
    row: tuple[str, bool, bytes],
    files: dict[str, bytes],
) -> None:
    """The store reports an outage on the jar's write, rename or delete, and
    the change may or may not have landed. The working set is read back: a
    change that landed stands and the request succeeds; one that did not is
    taken back and the outage goes on to the route."""

    rig = _Rig(server_type=ServerType.FABRIC)
    await rig.seed({"eula.txt": b"eula=true\n"})
    act = await arrange(rig)
    setattr(rig.faults, *fault)

    if answered:
        await act()
    else:
        with pytest.raises(ServerFileStorageUnavailableError):
            await act()

    rig.faults.clear()
    rel_path, enabled, content = row
    assert [
        (plugin.rel_path, plugin.enabled, plugin.sha256)
        for plugin in await rig.uow.plugins.list_for_server(rig.server.id)
    ] == [(rel_path, enabled, _sha256(content))]
    assert await _mods(rig) == files


class _AccessDenied(ClientError):  # type: ignore[misc]  # botocore is untyped
    """A 403 ``AccessDenied``, which the object client lets through raw."""

    def __init__(self, message: str) -> None:
        super().__init__(
            {
                "Error": {"Code": "AccessDenied", "Message": message},
                "ResponseMetadata": {"HTTPStatusCode": 403},
            },
            "DeleteObject",
        )


@pytest.mark.parametrize(
    ("enable", "answered"),
    [pytest.param(True, True, id="enable"), pytest.param(False, False, id="disable")],
)
async def test_a_toggle_whose_old_name_delete_is_refused_leaves_row_and_files_agreeing(  # noqa: E501
    enable: bool, answered: bool
) -> None:
    """The store refuses the delete of a file with a standing 403 and allows writes, so
    the rename copies the jar to its new name and keeps the old one. The refusal is
    read back as an outage is. An enable put the jar at the clean name the server
    loads, so it stands. A disable left it there, so the row goes back to enabled and
    the refusal goes on to the route."""

    rig = _Rig(server_type=ServerType.FABRIC)
    await rig.seed({"eula.txt": b"eula=true\n"})
    act = await _arrange_toggle(rig, enable=enable)
    rig.faults.error = _AccessDenied
    rig.faults.when = deletes_a_file

    if answered:
        await act()
    else:
        with pytest.raises(ClientError):
            await act()

    rig.faults.clear()
    assert [
        (plugin.rel_path, plugin.enabled)
        for plugin in await rig.uow.plugins.list_for_server(rig.server.id)
    ] == [("mods/mod.jar", True)]
    assert await _mods(rig) == {"mod.jar": _JAR, "mod.jar.disabled": _JAR}


async def test_a_landed_step_whose_read_back_also_fails_is_taken_back_and_repeatable() -> (  # noqa: E501
    None
):
    """The jar lands, and the store goes down before the write's last step and
    stays down for the read-back. Unsure whether the jar landed, the install
    takes its row back, so the repeat installs rather than finding the name
    taken."""

    rig = _Rig(server_type=ServerType.FABRIC)
    await rig.seed({"eula.txt": b"eula=true\n"})
    down = False

    def _down_from_the_pointer_rewrite(op: str, key: str) -> bool:
        nonlocal down
        down = down or _pointer_rewrite(op, key)
        return down

    rig.faults.when = _down_from_the_pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _install_mod(rig)

    rig.faults.clear()
    assert await rig.uow.plugins.list_for_server(rig.server.id) == []

    plugin = await _install_mod(rig)

    assert await rig.read(plugin.rel_path) == _JAR


@pytest.mark.parametrize(
    "put_answer_lost", [False, True], ids=["put-answered", "put-answer-lost"]
)
async def test_an_update_whose_old_jar_delete_fails_is_taken_back_and_finished_by_a_repeat(  # noqa: E501
    put_answer_lost: bool,
) -> None:
    """An update to a new file name writes the new jar, then deletes the old one.
    The store refuses that delete, after a write that was answered or whose answer was
    lost after it landed. The row goes back to the old version, so the repeat sees a
    file to replace and an old one to delete, and finishes the update."""

    rig = _Rig(server_type=ServerType.FABRIC)
    await rig.seed({"eula.txt": b"eula=true\n"})
    act = await _arrange_update(rig, to="mod-2.jar")
    rig.faults.when = _jar_delete
    if put_answer_lost:
        rig.faults.lose_response = _working_set_put("mod-2.jar")

    async def rows() -> list[tuple[str, str | None]]:
        plugins = await rig.uow.plugins.list_for_server(rig.server.id)
        return [(plugin.rel_path, plugin.sha256) for plugin in plugins]

    with pytest.raises(ServerFileStorageUnavailableError):
        await act()

    rig.faults.clear()
    assert await rows() == [("mods/mod.jar", _sha256(_V1))]

    await act()

    assert await rows() == [("mods/mod-2.jar", _sha256(_V2))]
    assert await _mods(rig) == {"mod-2.jar": _V2}


async def _op_uuids(rig: _Rig) -> list[str] | None:
    try:
        content = await rig.read("ops.json")
    except ServerFileNotFoundError:
        return None
    return [entry["uuid"] for entry in json.loads(content)]


@pytest.mark.parametrize("change", [AttachGroup, DetachGroup])
async def test_group_change_whose_file_write_hits_an_outage_stands_and_starts_synced(
    change: type[AttachGroup] | type[DetachGroup],
) -> None:
    """Both commit before they write the server's file, so the outage cannot
    take them back, and a repeated detach finds no attachment. So the change
    succeeds, and the regeneration it recorded as owed writes the file at the
    server's next start."""

    rig = _Rig()
    await rig.seed({"eula.txt": b"eula=true\n"})
    alice = Player(uuid.uuid4(), "alice")
    group = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("admins"),
        kind=GroupKind.OP,
        players=[alice],
    )
    rig.uow.groups.seed(group)
    ids: dict[str, Any] = {
        "community_id": _COMMUNITY,
        "group_id": group.id,
        "server_id": rig.server.id,
    }
    if change is DetachGroup:
        await AttachGroup(uow=rig.uow, file_store=rig.files)(**ids)
    before = await _op_uuids(rig)
    rig.faults.always()

    await change(uow=rig.uow, file_store=rig.files)(**ids)

    rig.faults.clear()
    attached = change is AttachGroup
    assert await rig.uow.groups.is_attached(group.id, rig.server.id) is attached
    assert await _op_uuids(rig) == before

    await _start(rig, FakeControlPlane(place_to=WorkerId(uuid.uuid4())))(**rig.scope)

    assert await _op_uuids(rig) == ([str(alice.uuid)] if attached else [])


# These callers write a file only when it does not already say what they need,
# so after a write that failed late nothing writes the file again. Only the
# generation that write bumped before it landed tells the Worker still holding
# the previous run's working set that it is stale.


def _holding_worker(rig: _Rig, generation: int) -> tuple[WorkerId, FakeControlPlane]:
    worker = WorkerId(uuid.uuid4())
    held = {(worker, rig.server.id): generation}
    return worker, FakeControlPlane(place_to=worker, held=held)


@pytest.mark.parametrize("late", ["attach", "start"])
async def test_a_player_file_left_by_a_late_failure_is_hydrated_at_start(
    late: str,
) -> None:
    """The owed ``ops.json`` lands, and then its write reports the outage: the
    attach's best-effort write, or the start's own. The start that follows finds
    the file current and writes nothing."""

    rig = _Rig()
    await rig.seed({"eula.txt": b"eula=true\n"})
    worker, control_plane = _holding_worker(rig, await rig.generation())
    alice = Player(uuid.uuid4(), "alice")
    group = PlayerGroup(
        id=GroupId.new(),
        community_id=_COMMUNITY,
        name=GroupName("admins"),
        kind=GroupKind.OP,
        players=[alice],
    )
    rig.uow.groups.seed(group)
    attach = AttachGroup(uow=rig.uow, file_store=rig.files)
    ids: dict[str, Any] = {
        "community_id": _COMMUNITY,
        "group_id": group.id,
        "server_id": rig.server.id,
    }
    if late == "attach":
        rig.faults.when = _pointer_rewrite
        await attach(**ids)
    else:
        rig.faults.always()
        await attach(**ids)
        rig.faults.when = _pointer_rewrite
        with pytest.raises(WorkingSetSeedFailedError):
            await _start(rig, control_plane)(**rig.scope)
        await _assert_not_started(rig, control_plane)
    rig.faults.clear()
    landed = await rig.generation()

    await _start(rig, control_plane)(**rig.scope)

    assert await _op_uuids(rig) == [str(alice.uuid)]
    assert await rig.generation() == landed
    assert ("hydrate", worker, rig.server.id) in control_plane.dispatched


async def test_a_port_change_left_by_a_late_failure_is_hydrated_at_start() -> None:
    """The port change commits its row, and then its ``server.properties``
    rewrite lands and reports the outage. Its repeat finds the file already on
    the new port and writes nothing."""

    rig = _Rig()
    await rig.seed(
        {"server.properties": b"server-port=25565\n", "eula.txt": b"eula=true\n"}
    )
    worker, control_plane = _holding_worker(rig, await rig.generation())
    update = UpdateServer(
        uow=rig.uow,
        clock=FakeClock(_NOW),
        file_store=rig.files,
        port_range=PortRange(start=25565, end=25664),
    )

    async def _allow(_: str) -> bool:
        return True

    rig.faults.when = _pointer_rewrite
    with pytest.raises(WorkingSetSeedFailedError):
        await update(**rig.scope, game_port=25570, authorize=_allow)
    rig.faults.clear()
    landed = await rig.generation()

    await update(**rig.scope, game_port=25570, authorize=_allow)
    await _start(rig, control_plane)(**rig.scope)

    assert await rig.read("server.properties") == b"server-port=25570\n"
    assert await rig.generation() == landed
    assert ("hydrate", worker, rig.server.id) in control_plane.dispatched


async def _commit(rig: _Rig, level: bytes) -> None:
    scope = (StorageCommunityId(_COMMUNITY.value), StorageServerId(rig.server.id.value))
    handle = await rig.storage.begin_snapshot(*scope)
    await rig.storage.write_snapshot(handle, tar_stream({"world/level.dat": level}))
    await rig.storage.commit_snapshot(handle)


async def test_a_commit_whose_flip_answer_is_lost_is_archived_by_the_next_backup() -> (
    None
):
    """A scheduled backup archives the server at rest. A snapshot commit's
    pointer write then lands and answers the outage, so its world is live. The
    commit bumped the generation before that write, so the next scheduled backup
    of the server at rest archives that world rather than skipping it as the one
    the first backup holds."""

    rig = _Rig()
    await _commit(rig, b"v1")
    create = CreateBackup(
        uow=rig.uow,
        backup_store=StorageBackupStoreAdapter(storage=rig.storage),
        snapshot_server=SnapshotServer(uow=rig.uow, control_plane=FakeControlPlane()),
        clock=FakeClock(_NOW),
        store_capacity=UnmeasuredStoreCapacity(),
    )
    first = await create(**rig.scope, source=BackupSource.SCHEDULED)
    rig.faults.lose_response = _pointer_rewrite
    with pytest.raises(StorageUnavailableError):
        await _commit(rig, b"v2")
    rig.faults.clear()

    second = await create(**rig.scope, source=BackupSource.SCHEDULED)

    assert (first.generation, second.generation) == (1, 2)


# The adapter's default retention. A full ring evicts its oldest entry once each
# further edit that captured a version has landed.
_RING = 10


async def _fill_ring(rig: _Rig, rel_path: str) -> None:
    for n in range(_RING + 1):
        await rig.files.write_file(
            **rig.scope, rel_path=rel_path, content=b"old-%d" % n
        )
    assert len(await rig.files.list_versions(**rig.scope, rel_path=rel_path)) == _RING


async def test_archive_extract_over_full_rings_is_still_finished_by_a_repeat() -> None:
    """An upload's bytes come from the request, so no eviction can take them
    away: the repeat converges with every member's ring full."""

    rig = _Rig()
    await _fill_ring(rig, "config/a.txt")
    await _fill_ring(rig, "config/b.txt")
    before = await rig.generation()
    upload = UploadFile(uow=rig.uow, file_store=rig.files)
    archive = _zip({"a.txt": b"first", "b.txt": b"second"})

    async def _extract() -> None:
        await upload(
            **rig.scope,
            dir_path="config",
            filename="pack.zip",
            content=io.BytesIO(archive),
            extract=True,
        )

    # The first member lands whole; the second is replaced but its pointer
    # rewrite fails.
    rewrites = 0

    def _second_rewrite(op: str, key: str) -> bool:
        nonlocal rewrites
        if _pointer_rewrite(op, key):
            rewrites += 1
            return rewrites == 2
        return False

    rig.faults.when = _second_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _extract()

    rig.faults.clear()
    await _extract()

    assert await rig.read("config/a.txt") == b"first"
    assert await rig.read("config/b.txt") == b"second"
    # Two bumps from the interrupted attempt's members, two from the repeat.
    assert await rig.generation() == before + 4


async def test_start_eula_write_over_a_full_ring_is_still_finished_by_a_repeat() -> (
    None
):
    rig = _Rig()
    await rig.seed({"server.properties": b"motd=hi\n"})
    await _fill_ring(rig, "eula.txt")
    worker = WorkerId(uuid.uuid4())
    control_plane = FakeControlPlane(place_to=worker)
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _start(rig, control_plane)(**rig.scope, accept_eula=True)

    rig.faults.clear()
    await _assert_not_started(rig, control_plane)

    await _start(rig, control_plane)(**rig.scope, accept_eula=True)

    assert await rig.read("eula.txt") == b"eula=true\n"
    assert control_plane.dispatched[-1] == ("start", worker, rig.server.id)


async def _client_modpack(rig: _Rig) -> Any:
    await rig.seed({"eula.txt": b"eula=true\n"})
    plugin = await _install_mod(rig)
    plugin.side = "client"
    await rig.uow.plugins.update(plugin)
    return await DownloadClientModpack(uow=rig.uow, cache=rig.cache)(**rig.scope)


async def test_closing_a_begun_client_modpack_releases_the_cache_client() -> None:
    """Closed while a jar is open: the zip closes that jar's cache stream, so no
    store client stays open behind it."""

    rig = _Rig(server_type=ServerType.FABRIC)
    stream = await _client_modpack(rig)
    await anext(stream)
    assert rig.faults.open_clients == 1

    await stream.aclose()

    assert rig.faults.open_clients == 0


async def test_a_client_modpack_closed_before_its_first_chunk_holds_nothing() -> None:
    rig = _Rig(server_type=ServerType.FABRIC)
    body = await started(await _client_modpack(rig))
    assert rig.faults.open_clients == 1

    await body.aclose()  # type: ignore[attr-defined]

    assert rig.faults.open_clients == 0


async def test_a_client_modpack_disconnected_during_a_pending_read_holds_nothing() -> (
    None
):
    """The disconnect lands while a jar's next chunk is pending, on the ASGI 2.3
    path Starlette cancels through a cancel scope: the cache stream unwinds
    inside the cancelled scope, and its client's release — which awaits — must
    still run to completion."""

    rig = _Rig(server_type=ServerType.FABRIC)
    stream = await _client_modpack(rig)
    rig.faults.stall_body = lambda key: key.startswith("plugin-cache/")
    response = ClosingStreamingResponse(await started(stream))

    async def _receive() -> Message:
        await rig.faults.stalled.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        return {"type": "http.disconnect"}

    async def _send(message: Message) -> None:
        return None

    await response({"type": "http", "asgi": {"spec_version": "2.3"}}, _receive, _send)

    assert rig.faults.open_clients == 0
