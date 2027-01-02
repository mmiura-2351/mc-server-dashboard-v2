"""A server delete whose removal of the server's file history meets an I/O error.

``DeleteServer`` packs the world into ``final.tar.gz``, then the fs prune removes
the working-set tree, ``versions/`` included (STORAGE.md Section 2.1). A removal
that fails must fail the delete, so the row stays, marked ``deletion_incomplete``,
and the retry removes what is left.

Runs ``DeleteServer`` over the real fs adapter, through the real servers seam,
with the database faked. The fault is one directory listing that fails with EIO,
as a failing disk's does.
"""

from __future__ import annotations

import datetime as dt
import errno
import logging
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.application.manage_server import DeleteServer
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ServerDeleteIncompleteError
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters import fs
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import RelPath
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers.fakes import FakeUnitOfWork
from tests.storage.helpers import publish
from tests.store_ownership import FakeStoreOwnership

_CREATED = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


def _server(community: CommunityId, server: ServerId) -> Server:
    return Server(
        id=server,
        community_id=community,
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_CREATED,
        updated_at=_CREATED,
    )


def _files(root: Path) -> dict[str, bytes | str]:
    """Every file and link under ``root``: a file's bytes, a link's target."""

    found: dict[str, bytes | str] = {}
    for path in sorted(root.rglob("*")):
        name = str(path.relative_to(root))
        if path.is_symlink():
            found[name] = os.readlink(path)
        elif path.is_file():
            found[name] = path.read_bytes()
    return found


def _fail_listing_once(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Make the first listing of ``directory`` through a descriptor fail with EIO."""

    target = os.stat(directory)
    real_scandir = os.scandir
    fired = False

    def scandir(path: Any = ".") -> Any:
        nonlocal fired
        if not fired and isinstance(path, int):
            opened = os.fstat(path)
            if (opened.st_dev, opened.st_ino) == (target.st_dev, target.st_ino):
                fired = True
                raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)


# Each fs publish and edit fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(20 * 10 + 30)
async def test_an_io_error_removing_versions_fails_the_delete_and_the_retry_removes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage = FsStorage(tmp_path)
    uow = FakeUnitOfWork()
    community = CommunityId(uuid.uuid4())
    doomed, other = ServerId(uuid.uuid4()), ServerId(uuid.uuid4())
    for server in (doomed, other):
        uow.servers.seed(_server(community, server))
        scope = (StorageCommunityId(community.value), StorageServerId(server.value))
        await publish(storage, *scope, {"config/a.txt": b"0" * 1000}, chunk=4096)
        for edit in range(3):
            # Each edit keeps the file's prior content under versions/.
            await storage.write_file(
                *scope, RelPath("config/a.txt"), bytes([edit]) * 1000
            )
    servers = tmp_path / "communities" / str(community.value) / "servers"
    versions = servers / str(doomed.value) / "versions"
    others = _files(servers / str(other.value))
    assert _files(versions)
    delete = DeleteServer(
        uow=uow,
        backup_store=StorageBackupStoreAdapter(storage=storage),
        ownership=FakeStoreOwnership(),
    )

    # No fault of an earlier test in this process holds back the line.
    monkeypatch.setattr(fs, "_io_fault_warnings", {})
    _fail_listing_once(monkeypatch, versions)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(ServerDeleteIncompleteError):
            await delete(community_id=community, server_id=doomed)

    assert uow.servers.by_id[doomed].deletion_incomplete
    assert any(
        "EIO" in record.getMessage() and str(versions) in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ), [record.getMessage() for record in caplog.records]

    await delete(community_id=community, server_id=doomed)

    assert doomed not in uow.servers.by_id
    assert not versions.exists()
    assert _files(servers / str(other.value)) == others
