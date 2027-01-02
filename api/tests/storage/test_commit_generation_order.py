"""A snapshot commit bumps the generation before it flips.

The commit writes the generation marker under the server lock immediately
before it flips the live pointer (the ``current`` symlink on fs), as a restore
and an at-rest edit do. So a commit that fails late never
leaves its world live at the old generation: whenever that world is live, the
generation is already past the one a Worker may hold. Each case fails one step
of a commit on one backend, then reads what a hydrate serves.
"""

from __future__ import annotations

import errno
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.servers.adapters.store_generation import (
    StorageGenerationReader,
)
from mc_server_dashboard_api.servers.domain import value_objects as servers
from mc_server_dashboard_api.storage.adapters import fs as fs_adapter
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.errors import StorageUnavailableError
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId,
    ServerId,
)
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Fault, Faults, faulty_s3_factory
from tests.storage.helpers import (
    drain,
    new_scope,
    read_tar,
    snapshot_dir,
    tar_stream,
)

OLD = {"world/level.dat": b"old"}
NEW = {"world/level.dat": b"new"}


@dataclass
class _Rig:
    storage: Storage
    faults: Faults
    root: Path
    community: CommunityId
    server: ServerId


def _rig(backend: str, tmp_path: Path) -> _Rig:
    faults = Faults()
    storage: Storage = (
        FsStorage(tmp_path)
        if backend == "fs"
        else ObjectStorage(faulty_s3_factory(FakeS3Store(), faults))
    )
    return _Rig(storage, faults, tmp_path, *new_scope())


async def _commit(
    rig: _Rig, files: dict[str, bytes], publisher: str | None = None
) -> int:
    handle = await rig.storage.begin_snapshot(rig.community, rig.server)
    await rig.storage.write_snapshot(handle, tar_stream(files))
    return await rig.storage.commit_snapshot(handle, publisher=publisher)


_Arm = Callable[[_Rig, pytest.MonkeyPatch], None]


def _marker_put(op: str, key: str) -> bool:
    return op == "put_object" and key.endswith("/generation")


def _pointer_put(op: str, key: str) -> bool:
    return op == "put_object" and key.endswith("/current.json")


def _object_fails(call: Fault) -> _Arm:
    def _arm(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        rig.faults.when = call

    return _arm


def _object_loses_the_answer(call: Fault) -> _Arm:
    def _arm(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        rig.faults.lose_response = call

    return _arm


def _fs_marker_write_fails(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def _write_marker(*_: object) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(rig.storage, "_write_marker", _write_marker)


def _fs_flip_fails(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    real_replace = os.replace

    def _replace(src: str | Path, dst: str | Path) -> None:
        if Path(dst).name == "current":
            raise OSError(errno.EIO, "Input/output error")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _replace)


def _fs_fsync_after_the_flip_fails(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    server_root = snapshot_dir(rig.root, rig.community, rig.server).parent.parent
    link = server_root / "current"
    prior_target = os.readlink(link)
    real_fsync_dir = fs_adapter._fsync_dir

    def _fsync_dir(path: Path) -> None:
        if path == server_root and os.readlink(link) != prior_target:
            raise OSError(errno.EIO, "Input/output error")
        real_fsync_dir(path)

    monkeypatch.setattr(fs_adapter, "_fsync_dir", _fsync_dir)


# 13 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(13 * 10 + 30)
@pytest.mark.parametrize(
    ("backend", "arm", "live", "advanced"),
    [
        pytest.param(
            "object", _object_fails(_marker_put), OLD, 0, id="object-bump-fails"
        ),
        pytest.param(
            "object", _object_fails(_pointer_put), OLD, 1, id="object-flip-fails"
        ),
        pytest.param(
            "object",
            _object_loses_the_answer(_pointer_put),
            NEW,
            1,
            id="object-flip-answer-lost",
        ),
        pytest.param("fs", _fs_marker_write_fails, OLD, 0, id="fs-bump-fails"),
        pytest.param("fs", _fs_flip_fails, OLD, 1, id="fs-flip-fails"),
        pytest.param(
            "fs", _fs_fsync_after_the_flip_fails, NEW, 1, id="fs-fsync-after-the-flip"
        ),
    ],
)
async def test_a_commit_failing_late_never_leaves_its_world_at_the_old_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    arm: _Arm,
    live: dict[str, bytes],
    advanced: int,
) -> None:
    """A commit that failed may have published, and whenever its
    world is live the generation is past the one a Worker may hold, so that
    Worker hydrates it instead of booting its older scratch, and a scheduled
    backup does not take it for the world it last archived. A bump that never
    landed publishes nothing; a flip that never landed leaves the old world one
    generation ahead, which a holder only hydrates again."""

    rig = _rig(backend, tmp_path)
    before = await _commit(rig, OLD)
    arm(rig, monkeypatch)

    with pytest.raises(StorageUnavailableError):
        await _commit(rig, NEW)
    monkeypatch.undo()
    rig.faults.clear()

    source = rig.storage.open_hydrate_source(rig.community, rig.server)
    files = read_tar(await drain(source))
    assert (files, source.generation) == (live, before + advanced)


@pytest.mark.timeout(13 * 10 + 30)
@pytest.mark.parametrize(
    ("backend", "arm"),
    [
        pytest.param("object", _object_fails(_pointer_put), id="object"),
        pytest.param("fs", _fs_flip_fails, id="fs"),
    ],
)
async def test_a_stamp_tells_whether_its_commit_flipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, arm: _Arm
) -> None:
    """A commit whose flip failed leaves the stamp naming its Worker over the
    world from before, and the stamp the servers context reads says its commit
    did not flip; the same Worker's next commit that lands says it did."""

    rig = _rig(backend, tmp_path)
    reader = StorageGenerationReader(storage=rig.storage, uploads=SnapshotUploads())
    community = servers.CommunityId(rig.community.value)
    server = servers.ServerId(rig.server.value)
    await _commit(rig, OLD, publisher="worker-a")
    arm(rig, monkeypatch)

    with pytest.raises(StorageUnavailableError):
        await _commit(rig, NEW, publisher="worker-b")
    monkeypatch.undo()
    rig.faults.clear()
    failed = await reader.current_stamp(community_id=community, server_id=server)
    await _commit(rig, NEW, publisher="worker-b")
    landed = await reader.current_stamp(community_id=community, server_id=server)

    assert [(s.publisher, s.flipped) for s in (failed, landed)] == [
        ("worker-b", False),
        ("worker-b", True),
    ]
