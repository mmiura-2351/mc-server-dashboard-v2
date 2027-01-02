"""A store outage at the servers file seam, and what a failed write leaves.

Driven through the production adapters: the :class:`StorageFileStoreAdapter` seam over
the real :class:`ObjectStorage`, on the in-memory S3 stub with an outage injected at a
chosen call.

1. **No storage type crosses the seam.** Every ``FileStore`` method that reaches the
   store reports an outage as :class:`ServerFileStorageUnavailableError`.

2. **What an interrupted write leaves behind, and what a repeat then does.** The seam
   only names the outage; a route answers it 503 because the repeat converges: it
   finishes the change, or answers a 404 or a 409 that shows what stands. The tests
   below pin, per operation, the aftermath that decision rests on:

   - ``write_file`` / ``make_dir`` / ``retain_if_changed`` converge: the repeat finishes
     the job, generation bump included — with the file's version ring full as well as
     empty.
   - ``delete_file`` / ``delete_dir`` / ``rename_file`` / ``rename_dir`` do not finish
     once the mutation itself has landed: the repeat finds the source gone (a miss) or
     the destination occupied, and says so.
   - ``rollback`` converges, with the ring full as well: the write it makes prunes the
     ring only once it has landed, so an interrupted one never evicts the version being
     rolled back to.

Every edit bumps the generation before it changes the working set, so whatever an
interrupted edit left live is live at an advanced generation: a Worker still holding the
old one hydrates instead of booting it. The edit's last step, the pointer rewrite, is
where these tests interrupt it after its mutation has landed.

The fs backend is driven only for edits that fail before they change anything: at their
bump, with its generation-marker write failing, or at the version they keep, with the
helper for that step failing. Elsewhere it is not: it raises the same storage outage
type for a device fault (pinned for every Port method in
``tests/storage/test_outage_contract.py``), and only the object stub can fail one exact
call of a multi-call operation.
"""

from __future__ import annotations

import asyncio
import errno
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import ClientDisconnect
from starlette.types import Message

from mc_server_dashboard_api.http_streaming import ClosingStreamingResponse, started
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.domain.errors import (
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.file_store import VersionOrigin
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.errors import ObjectStoreUnreachableError
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Faults, deletes_a_file, faulty_s3_factory
from tests.storage.helpers import drain, tar_stream


class _Rig:
    """One published server behind the seam, with the outage switch exposed.

    On the object stub unless ``fs_root`` is given; ``faults`` drives only the
    object backend.
    """

    def __init__(self, fs_root: Path | None = None) -> None:
        self.backing = FakeS3Store()
        self.faults = Faults()
        self.storage: ObjectStorage | FsStorage = (
            ObjectStorage(faulty_s3_factory(self.backing, self.faults))
            if fs_root is None
            else FsStorage(fs_root)
        )
        self.seam = StorageFileStoreAdapter(storage=self.storage)
        self.community = CommunityId(uuid.uuid4())
        self.server = ServerId(uuid.uuid4())

    @property
    def scope(self) -> dict[str, Any]:
        return {"community_id": self.community, "server_id": self.server}

    @property
    def _storage_scope(self) -> tuple[StorageCommunityId, StorageServerId]:
        return (
            StorageCommunityId(self.community.value),
            StorageServerId(self.server.value),
        )

    async def publish(self, files: dict[str, bytes]) -> None:
        handle = await self.storage.begin_snapshot(*self._storage_scope)
        await self.storage.write_snapshot(handle, tar_stream(files))
        await self.storage.commit_snapshot(handle)

    async def generation(self) -> int:
        return await self.storage.current_generation(*self._storage_scope)

    async def read(self, rel_path: str) -> bytes:
        return await self.seam.read_file(**self.scope, rel_path=rel_path)

    async def names(self, rel_path: str = ".") -> set[str]:
        entries = await self.seam.list_dir(**self.scope, rel_path=rel_path)
        return {entry.name for entry in entries}


def _generation_bump(op: str, key: str) -> bool:
    """The first write of every authoritative edit: the generation marker's."""

    return op == "put_object" and key.endswith("/generation")


def _pointer_rewrite(op: str, key: str) -> bool:
    """The pointer write: an in-place edit's last step, a first publish's flip."""

    return op == "put_object" and key.endswith("/current.json")


def _file_put(op: str, key: str) -> bool:
    """The write's own PUT of ``server.properties``."""

    return op == "put_object" and key.endswith("/server.properties")


async def _published(fs_root: Path | None = None) -> _Rig:
    rig = _Rig(fs_root)
    await rig.publish(
        {
            "server.properties": b"motd=old\n",
            "world/level.dat": b"level",
            "world/session.lock": b"lock",
        }
    )
    return rig


_Call = Callable[[_Rig], Awaitable[object]]

_CALLS: dict[str, _Call] = {
    "read_file": lambda r: r.seam.read_file(**r.scope, rel_path="server.properties"),
    "open_file_stream": lambda r: drain(
        r.seam.open_file_stream(**r.scope, rel_path="server.properties")
    ),
    "list_dir": lambda r: r.seam.list_dir(**r.scope, rel_path="world"),
    "path_exists": lambda r: r.seam.path_exists(**r.scope, rel_path="world"),
    "write_file": lambda r: r.seam.write_file(
        **r.scope, rel_path="server.properties", content=b"motd=new\n"
    ),
    "retain_if_changed": lambda r: r.seam.retain_if_changed(
        **r.scope, rel_path="server.properties"
    ),
    "record_origin": lambda r: r.seam.record_origin(
        **r.scope,
        rel_path="server.properties",
        version_id="0" * 20 + "-abcdef01",
        origin=VersionOrigin(actor_id=None, operation="file:write"),
    ),
    "delete_file": lambda r: r.seam.delete_file(
        **r.scope, rel_path="server.properties"
    ),
    "delete_dir": lambda r: r.seam.delete_dir(**r.scope, rel_path="world"),
    "rename_file": lambda r: r.seam.rename_file(
        **r.scope, from_path="server.properties", to_path="renamed.properties"
    ),
    "rename_dir": lambda r: r.seam.rename_dir(
        **r.scope, from_path="world", to_path="world2"
    ),
    "make_dir": lambda r: r.seam.make_dir(**r.scope, rel_path="plugins"),
    "download_dir": lambda r: drain(r.seam.download_dir(**r.scope, rel_path="world")),
    "export_dir": lambda r: drain(
        r.seam.export_dir(**r.scope, rel_path=".", extra=[("meta.json", b"{}")])
    ),
    "list_versions": lambda r: r.seam.list_versions(
        **r.scope, rel_path="server.properties"
    ),
    "read_version": lambda r: r.seam.read_version(
        **r.scope, rel_path="server.properties", version_id="0" * 20 + "-abcdef01"
    ),
    "rollback": lambda r: r.seam.rollback(
        **r.scope, rel_path="server.properties", version_id="0" * 20 + "-abcdef01"
    ),
}


@pytest.mark.parametrize("method", sorted(_CALLS))
async def test_a_store_outage_crosses_the_seam_as_the_servers_type(method: str) -> None:
    """Whichever ``FileStore`` method the outage strikes, the servers layer sees
    its own error and never a storage one — the seam's documented contract."""

    rig = await _published()
    rig.faults.always()

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS[method](rig)


async def test_dir_zip_outage_while_listing_a_subdirectory_aborts_the_zip() -> None:
    """The zip walk skips a subdirectory that vanished or is refused. One the
    store could not LIST is neither: skipping it would finish a well-formed zip
    that silently lacks a whole subtree."""

    rig = await _published()
    # The requested root lists fine; only the walk's descent into ``world`` fails.
    rig.faults.when = lambda op, key: (
        op == "list_level" and "/snapshots/" in key and key.endswith("/world/")
    )

    with pytest.raises(ServerFileStorageUnavailableError):
        await drain(rig.seam.download_dir(**rig.scope, rel_path="."))


async def test_write_interrupted_before_the_file_is_replaced_keeps_the_old_bytes() -> (
    None
):
    """The generation is bumped before the file is replaced, so it is one ahead of bytes
    that did not change: a Worker holding the old generation hydrates the same world
    again, and nothing is booted stale."""

    rig = await _published()
    before = await rig.generation()
    rig.faults.when = _file_put

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["write_file"](rig)

    rig.faults.clear()
    assert await rig.read("server.properties") == b"motd=old\n"
    assert await rig.generation() == before + 1


@pytest.mark.parametrize(
    ("fail", "lose", "live", "advanced"),
    [
        pytest.param(_pointer_rewrite, None, b"motd=new\n", 1, id="pointer-fails"),
        pytest.param(None, _file_put, b"motd=new\n", 1, id="put-answer-lost"),
        pytest.param(_generation_bump, None, b"motd=old\n", 0, id="bump-fails"),
        pytest.param(None, _generation_bump, b"motd=old\n", 1, id="bump-answer-lost"),
    ],
)
async def test_a_write_failing_late_never_leaves_its_bytes_at_the_old_generation(
    fail: Callable[[str, str], bool] | None,
    lose: Callable[[str, str], bool] | None,
    live: bytes,
    advanced: int,
) -> None:
    """A write may have been applied when it reports the outage, and whenever its bytes
    are live the generation is already past the one a Worker may hold, so that Worker
    hydrates them instead of booting the old file. Repeating the same write finishes the
    job."""

    rig = await _published()
    before = await rig.generation()
    if fail is not None:
        rig.faults.when = fail
    if lose is not None:
        rig.faults.lose_response = lose

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["write_file"](rig)

    rig.faults.clear()
    assert await rig.read("server.properties") == live
    assert await rig.generation() == before + advanced

    await _CALLS["write_file"](rig)

    assert await rig.read("server.properties") == b"motd=new\n"
    assert await rig.generation() == before + advanced + 1


async def test_first_write_of_an_unpublished_server_is_finished_by_a_repeat() -> None:
    """A never-published server takes the publish path instead of the in-place edit. Its
    flip lands but its answer is lost: the file is published, and at generation 1, as
    the bump comes before the flip. The repeat edits it in place and bumps again."""

    rig = _Rig()
    rig.faults.lose_response = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await rig.seam.write_file(
            **rig.scope, rel_path="eula.txt", content=b"eula=true\n"
        )

    rig.faults.clear()
    assert await rig.read("eula.txt") == b"eula=true\n"
    assert await rig.generation() == 1

    await rig.seam.write_file(**rig.scope, rel_path="eula.txt", content=b"eula=true\n")

    assert await rig.read("eula.txt") == b"eula=true\n"
    assert await rig.generation() == 2


async def test_make_dir_whose_marker_answer_is_lost_is_finished_by_a_repeat() -> None:
    rig = await _published()
    before = await rig.generation()
    rig.faults.lose_response = lambda op, key: (
        op == "put_object" and key.endswith("/plugins/.dir")
    )

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["make_dir"](rig)

    rig.faults.clear()
    assert "plugins" in await rig.names()
    assert await rig.generation() == before + 1

    await _CALLS["make_dir"](rig)

    assert await rig.seam.list_dir(**rig.scope, rel_path="plugins") == []
    assert await rig.generation() == before + 2


async def test_retain_interrupted_after_its_capture_is_a_no_op_on_repeat() -> None:
    """The running-edit snapshot: the version is captured, then pruning the ring
    hits the outage. The repeat finds the newest version already equal to the
    file and captures nothing more."""

    rig = await _published()
    captured = False

    def _after_capture(op: str, key: str) -> bool:
        nonlocal captured
        if op == "copy_object":
            captured = True
            return False
        return captured and op == "list_objects" and "/versions/" in key

    rig.faults.when = _after_capture

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["retain_if_changed"](rig)

    rig.faults.clear()
    await _CALLS["retain_if_changed"](rig)

    versions = await rig.seam.list_versions(**rig.scope, rel_path="server.properties")
    assert len(versions) == 1
    assert await rig.read("server.properties") == b"motd=old\n"


async def test_delete_file_interrupted_after_the_delete_is_a_miss_on_repeat() -> None:
    """The file is gone, at the generation the interrupted attempt bumped first.
    The repeat finds nothing to delete and reports the miss — a 404 at the route
    — leaving the generation where the interrupted attempt left it."""

    rig = await _published()
    before = await rig.generation()
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["delete_file"](rig)

    rig.faults.clear()
    assert "server.properties" not in await rig.names()

    with pytest.raises(ServerFileNotFoundError):
        await _CALLS["delete_file"](rig)
    assert await rig.generation() == before + 1


async def test_delete_dir_interrupted_after_its_last_object_is_a_miss_on_repeat() -> (
    None
):
    rig = await _published()
    before = await rig.generation()
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["delete_dir"](rig)

    rig.faults.clear()
    with pytest.raises(ServerFileNotFoundError):
        await _CALLS["delete_dir"](rig)
    assert await rig.generation() == before + 1


async def test_rename_file_interrupted_between_copy_and_delete_leaves_both_names() -> (
    None
):
    """Source and destination both exist. The rename use case refuses an
    occupied destination, so the repeat is a 409 ``destination_exists`` rather
    than the rename finishing."""

    rig = await _published()
    rig.faults.when = deletes_a_file

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["rename_file"](rig)

    rig.faults.clear()
    assert {"server.properties", "renamed.properties"} <= await rig.names()
    assert await rig.seam.path_exists(**rig.scope, rel_path="renamed.properties")


async def test_rename_file_interrupted_after_the_delete_is_a_miss_on_repeat() -> None:
    rig = await _published()
    before = await rig.generation()
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["rename_file"](rig)

    rig.faults.clear()
    with pytest.raises(ServerFileNotFoundError):
        await _CALLS["rename_file"](rig)
    assert await rig.generation() == before + 1


async def test_rename_dir_interrupted_between_copy_and_delete_leaves_both_trees() -> (
    None
):
    rig = await _published()
    rig.faults.when = deletes_a_file

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["rename_dir"](rig)

    rig.faults.clear()
    assert await rig.names("world") == {"level.dat", "session.lock"}
    assert await rig.names("world2") == {"level.dat", "session.lock"}


# The adapter's default retention: a full ring evicts its oldest entry once each further
# edit that captured a version has landed, which is the state-dependent half of each
# write's aftermath.
_RING = 10


async def _with_a_full_ring(
    fs_root: Path | None = None,
) -> tuple[_Rig, list[str]]:
    """A published server whose ``server.properties`` ring is full, newest first."""

    rig = await _published(fs_root)
    for n in range(_RING):
        await rig.seam.write_file(
            **rig.scope, rel_path="server.properties", content=b"motd=%d\n" % n
        )
    versions = [
        version.version_id
        for version in await rig.seam.list_versions(
            **rig.scope, rel_path="server.properties"
        )
    ]
    assert len(versions) == _RING
    return rig, versions


async def test_write_with_a_full_ring_is_still_finished_by_a_repeat() -> None:
    """The file converges whatever the ring holds: the bytes come from the
    request, not from a retained version. What the repeat costs is history — its
    own capture retains the already-written bytes and evicts one more of the
    oldest versions than a first-time success would have."""

    rig, versions = await _with_a_full_ring()
    before = await rig.generation()
    rig.faults.when = _pointer_rewrite

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["write_file"](rig)

    rig.faults.clear()
    await _CALLS["write_file"](rig)

    assert await rig.read("server.properties") == b"motd=new\n"
    assert await rig.generation() == before + 2
    after = [
        version.version_id
        for version in await rig.seam.list_versions(
            **rig.scope, rel_path="server.properties"
        )
    ]
    assert len(after) == _RING
    # Two captures for one logical write: the two oldest versions are gone.
    assert set(versions[-2:]).isdisjoint(after)
    assert set(versions[:-2]) <= set(after)


async def test_retain_with_a_full_ring_is_still_a_no_op_on_repeat() -> None:
    """The running-edit snapshot with a full ring: the interrupted attempt has
    captured the file, and the repeat's dedup finds that capture, so nothing
    more is retained and nothing more is evicted."""

    rig, versions = await _with_a_full_ring()
    captured = False

    def _after_capture(op: str, key: str) -> bool:
        nonlocal captured
        if op == "copy_object":
            captured = True
            return False
        return captured and op == "list_objects" and "/versions/" in key

    rig.faults.when = _after_capture

    with pytest.raises(ServerFileStorageUnavailableError):
        await _CALLS["retain_if_changed"](rig)

    rig.faults.clear()
    interrupted = await rig.seam.list_versions(
        **rig.scope, rel_path="server.properties"
    )
    await _CALLS["retain_if_changed"](rig)

    assert (
        await rig.seam.list_versions(**rig.scope, rel_path="server.properties")
        == interrupted
    )
    assert set(versions) <= {version.version_id for version in interrupted}


async def test_rollback_to_the_oldest_version_of_a_full_ring_converges_on_repeat() -> (
    None
):
    """The rollback reads the target version, then writes it, and that write first
    captures the current file. With a full ring, the prune after the write would evict
    the target, but the write is interrupted at its pointer rewrite, after its bytes
    landed and before the prune. The restored bytes are readable at the bumped
    generation, and the same rollback again finds the version and restores it."""

    rig, versions = await _with_a_full_ring()
    oldest = versions[-1]
    restored = await rig.seam.read_version(
        **rig.scope, rel_path="server.properties", version_id=oldest
    )
    before = await rig.generation()
    rig.faults.when = _pointer_rewrite

    async def _rollback() -> None:
        await rig.seam.rollback(
            **rig.scope, rel_path="server.properties", version_id=oldest
        )

    with pytest.raises(ServerFileStorageUnavailableError):
        await _rollback()

    rig.faults.clear()
    assert await rig.read("server.properties") == restored
    assert await rig.generation() == before + 1

    await _rollback()

    assert await rig.read("server.properties") == restored
    assert await rig.generation() == before + 2


@pytest.mark.parametrize(
    "backend",
    [
        "object",
        # 77 fsyncs on the fs backend, at 10 s each plus 30 s.
        pytest.param("fs", marks=pytest.mark.timeout(77 * 10 + 30)),
    ],
)
async def test_rollback_interrupted_at_its_bump_keeps_the_version_it_restores(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rollback's write captures the current file, then fails at the generation
    bump, before anything changes. The ring is pruned only once an edit has landed, so
    the version being rolled back to is still there, and the repeat restores it."""

    rig, versions = await _with_a_full_ring(tmp_path if backend == "fs" else None)
    oldest = versions[-1]
    unchanged = await rig.read("server.properties")
    restored = await rig.seam.read_version(
        **rig.scope, rel_path="server.properties", version_id=oldest
    )
    if backend == "fs":

        def _write_marker(*_: object) -> None:
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(rig.storage, "_write_marker", _write_marker)
    else:
        rig.faults.when = _generation_bump

    async def _rollback() -> None:
        await rig.seam.rollback(
            **rig.scope, rel_path="server.properties", version_id=oldest
        )

    with pytest.raises(ServerFileStorageUnavailableError):
        await _rollback()

    monkeypatch.undo()
    rig.faults.clear()
    assert await rig.read("server.properties") == unchanged
    assert oldest in [
        version.version_id
        for version in await rig.seam.list_versions(
            **rig.scope, rel_path="server.properties"
        )
    ]

    await _rollback()

    assert await rig.read("server.properties") == restored


def _eio(*_: object) -> None:
    raise OSError(errno.EIO, "Input/output error")


def _fail_the_bump(rig: _Rig, backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every edit at its generation bump: after it kept the file's version,
    before it changes anything."""

    if backend == "fs":
        monkeypatch.setattr(rig.storage, "_write_marker", _eio)
    else:
        rig.faults.when = _generation_bump


def _fail_the_copy(rig: _Rig, backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every edit once its copy of the file's version has landed: a lost answer
    on object, which is no answer at all, and on fs an error after the rename, as a
    failed sync of the ring's directory raises."""

    if isinstance(rig.storage, FsStorage):
        land = rig.storage._atomic_copy

        def _atomic_copy(source: Path, target: Path) -> None:
            land(source, target)
            _eio()

        monkeypatch.setattr(rig.storage, "_atomic_copy", _atomic_copy)
    else:
        rig.faults.error = ObjectStoreUnreachableError
        rig.faults.lose_response = lambda op, key: op == "copy_object"


def _fail_the_compare(rig: _Rig, backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every edit at the bump, and a repeat already at its compare of the file
    with the version a failed edit kept: the ring's ``LIST`` on object."""

    _fail_the_bump(rig, backend, monkeypatch)
    if backend == "fs":
        monkeypatch.setattr(rig.storage, "_matches_newest_version", _eio)
    else:
        rig.faults.when = lambda op, key: (
            _generation_bump(op, key) or (op == "list_objects" and "/versions/" in key)
        )


def _fail_the_removal(rig: _Rig, backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every edit at the bump, and a repeat already at its removal of the
    version a failed edit kept: the ring's ``DELETE`` on object."""

    _fail_the_bump(rig, backend, monkeypatch)
    if backend == "fs":
        monkeypatch.setattr(rig.storage, "_remove_version", _eio)
    else:
        rig.faults.when = lambda op, key: (
            _generation_bump(op, key) or (op == "delete_object" and "/versions/" in key)
        )


_FAULTS = {
    "at-the-bump": _fail_the_bump,
    "after-the-copy": _fail_the_copy,
    "at-the-compare": _fail_the_compare,
    "at-the-removal": _fail_the_removal,
}


_Edit = Callable[[_Rig, VersionOrigin | None], Awaitable[None]]

_EDITS: dict[str, _Edit] = {
    "write": lambda r, origin: r.seam.write_file(
        **r.scope, rel_path="server.properties", content=b"motd=new\n", origin=origin
    ),
    "delete": lambda r, origin: r.seam.delete_file(
        **r.scope, rel_path="server.properties", origin=origin
    ),
}


async def _history(rig: _Rig) -> list[tuple[bytes, VersionOrigin | None]]:
    """The ring of ``server.properties``, newest first: each version's bytes and
    origin."""

    return [
        (
            await rig.seam.read_version(
                **rig.scope, rel_path="server.properties", version_id=v.version_id
            ),
            v.origin,
        )
        for v in await rig.seam.list_versions(**rig.scope, rel_path="server.properties")
    ]


@pytest.mark.parametrize("fault", list(_FAULTS))
@pytest.mark.parametrize("edit", sorted(_EDITS))
@pytest.mark.parametrize(
    "backend",
    [
        "object",
        # 81 fsyncs on the fs backend, at 10 s each plus 30 s.
        pytest.param("fs", marks=pytest.mark.timeout(81 * 10 + 30)),
    ],
)
async def test_failed_edits_before_the_one_that_lands_cost_what_one_edit_costs(
    backend: str,
    edit: str,
    fault: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each failed attempt fails with nothing changed: at the bump, once its copy of the
    file's version has landed, or already at replacing the version an earlier attempt
    kept. A version an attempt kept stays pending, equal to the file, until a repeat has
    replaced it with its own copy, so the edit that lands leaves the ring a single edit
    leaves: the replaced content once, then every version before it but the oldest."""

    rig, _ = await _with_a_full_ring(tmp_path if backend == "fs" else None)
    replaced = await rig.read("server.properties")
    before = [content for content, _ in await _history(rig)]
    _FAULTS[fault](rig, backend, monkeypatch)

    for _ in range(3):
        with pytest.raises(ServerFileStorageUnavailableError):
            await _EDITS[edit](rig, None)

    monkeypatch.undo()
    rig.faults.clear()
    await _EDITS[edit](rig, None)

    assert [content for content, _ in await _history(rig)] == [replaced, *before[:-1]]


@pytest.mark.parametrize(
    "landed",
    [VersionOrigin(actor_id=uuid.uuid4(), operation="file:write"), None],
    ids=["an-origin", "no-origin"],
)
@pytest.mark.parametrize("edit", sorted(_EDITS))
@pytest.mark.parametrize(
    "backend",
    [
        "object",
        # 85 fsyncs on the fs backend, at 10 s each plus 30 s.
        pytest.param("fs", marks=pytest.mark.timeout(85 * 10 + 30)),
    ],
)
async def test_the_version_kept_past_failed_edits_names_the_edit_that_landed(
    backend: str,
    edit: str,
    landed: VersionOrigin | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version names the change that replaced its content. The failed attempts
    replaced nothing, so the version kept of the replaced content names the edit that
    landed, or nobody when that edit gives no origin."""

    rig, _ = await _with_a_full_ring(tmp_path if backend == "fs" else None)
    replaced = await rig.read("server.properties")
    failed = VersionOrigin(actor_id=uuid.uuid4(), operation="file:write")
    _fail_the_bump(rig, backend, monkeypatch)

    for _ in range(2):
        with pytest.raises(ServerFileStorageUnavailableError):
            await _EDITS[edit](rig, failed)

    monkeypatch.undo()
    rig.faults.clear()
    await _EDITS[edit](rig, landed)

    assert [
        origin for content, origin in await _history(rig) if content == replaced
    ] == [landed]


def _holds_nothing(rig: _Rig) -> bool:
    """No reader lease and no store client is still open behind the seam."""

    return rig.storage._leases == {} and rig.faults.open_clients == 0


async def test_closing_a_begun_file_stream_releases_its_lease_at_once() -> None:
    """The seam's stream wraps Storage's. Closing the outer one must close the
    inner one with it — ``async for`` does not — or the reader lease and the
    client stay held until the interpreter finalizes the abandoned generator."""

    rig = await _published()
    stream = rig.seam.open_file_stream(**rig.scope, rel_path="server.properties")
    await anext(stream)
    assert not _holds_nothing(rig)

    await stream.aclose()  # type: ignore[attr-defined]

    assert _holds_nothing(rig)


async def test_closing_a_begun_dir_zip_releases_its_view_and_its_open_member() -> None:
    """Closed while a member is open: the view's lease AND that member's client
    are released at once."""

    rig = await _published()
    stream = rig.seam.download_dir(**rig.scope, rel_path="world")
    await anext(stream)
    assert not _holds_nothing(rig)

    await stream.aclose()  # type: ignore[attr-defined]

    assert _holds_nothing(rig)


async def test_a_dir_zip_that_fails_mid_walk_holds_nothing_afterwards() -> None:
    rig = await _published()
    rig.faults.when = lambda op, key: (
        op == "get_object" and key.endswith("/world/session.lock")
    )

    with pytest.raises(ServerFileStorageUnavailableError):
        await drain(rig.seam.download_dir(**rig.scope, rel_path="world"))

    assert _holds_nothing(rig)


async def test_a_completed_dir_zip_holds_nothing_afterwards() -> None:
    rig = await _published()

    await drain(rig.seam.download_dir(**rig.scope, rel_path="."))

    assert _holds_nothing(rig)


@pytest.mark.parametrize("target", ["file", "directory"])
async def test_a_download_whose_client_disconnects_holds_nothing_afterwards(
    target: str,
) -> None:
    """The route's own composition — the seam's stream, begun, in the closing
    response — with the client gone after the first body chunk. Starlette stops
    there and leaves the body suspended; the response closes it, and the close
    reaches Storage."""

    rig = await _published()
    source = (
        rig.seam.open_file_stream(**rig.scope, rel_path="world/level.dat")
        if target == "file"
        else rig.seam.download_dir(**rig.scope, rel_path="world")
    )
    response = ClosingStreamingResponse(await started(source))
    assert not _holds_nothing(rig)

    async def _receive() -> Message:
        return {"type": "http.disconnect"}

    async def _send(message: Message) -> None:
        if message["type"] == "http.response.body":
            raise OSError("client went away")

    with pytest.raises(ClientDisconnect):
        await response(
            {"type": "http", "asgi": {"spec_version": "2.4"}}, _receive, _send
        )

    assert _holds_nothing(rig)


# What the installed Uvicorn advertises: below 2.4, Starlette watches for the
# disconnect itself and cancels the streaming task through a cancel scope.
_ASGI_2_3 = {"type": "http", "asgi": {"spec_version": "2.3"}}
_ASGI_2_4 = {"type": "http", "asgi": {"spec_version": "2.4"}}


def _download_source(rig: _Rig, target: str) -> AsyncIterator[bytes]:
    if target == "file":
        return rig.seam.open_file_stream(**rig.scope, rel_path="world/level.dat")
    return rig.seam.download_dir(**rig.scope, rel_path="world")


async def _never() -> None:
    await asyncio.Event().wait()


@pytest.mark.parametrize("target", ["file", "directory"])
async def test_a_download_closed_before_its_first_chunk_holds_nothing(
    target: str,
) -> None:
    """``started`` has begun the stream — lease taken, client open — and the
    stream it returns is closed without ever being iterated."""

    rig = await _published()
    body = await started(_download_source(rig, target))
    assert not _holds_nothing(rig)

    await body.aclose()  # type: ignore[attr-defined]

    assert _holds_nothing(rig)


@pytest.mark.parametrize("target", ["file", "directory"])
@pytest.mark.parametrize("asgi", ["2.3", "2.4"])
async def test_a_download_disconnected_before_its_first_body_chunk_holds_nothing(
    target: str, asgi: str
) -> None:
    """The client is gone before any body chunk is sent: on ASGI 2.4 the header
    send fails; below it the disconnect cancels a header send still in flight.
    Either way the response never iterates the body it must still close."""

    rig = await _published()
    response = ClosingStreamingResponse(await started(_download_source(rig, target)))

    async def _receive() -> Message:
        return {"type": "http.disconnect"}

    async def _send(message: Message) -> None:
        if asgi == "2.4":
            raise OSError("client went away")
        await _never()

    if asgi == "2.4":
        with pytest.raises(ClientDisconnect):
            await response(_ASGI_2_4, _receive, _send)
    else:
        await response(_ASGI_2_3, _receive, _send)

    assert _holds_nothing(rig)


@pytest.mark.parametrize("target", ["file", "directory"])
async def test_a_download_disconnected_during_a_pending_read_holds_nothing(
    target: str,
) -> None:
    """The case the response's final close is too late for. The disconnect lands
    while the next chunk's read is pending, so the cancel scope throws the
    cancellation INTO that read and the streams unwind right there — inside a
    scope that cancels every further ``await``. Releasing the store's client
    awaits (the test double's exit yields to the loop, as a real client's does),
    so each layer has to shield what it releases, or the release is abandoned
    halfway and the client is never returned."""

    rig = await _published()
    # The file bodies only; the pointer and marker reads answer normally.
    rig.faults.stall_body = lambda key: "/snapshots/" in key
    response = ClosingStreamingResponse(await started(_download_source(rig, target)))

    async def _receive() -> Message:
        await rig.faults.stalled.wait()
        # Let the response reach the read that will never answer.
        for _ in range(5):
            await asyncio.sleep(0)
        return {"type": "http.disconnect"}

    async def _send(message: Message) -> None:
        return None

    await response(_ASGI_2_3, _receive, _send)

    assert _holds_nothing(rig)
