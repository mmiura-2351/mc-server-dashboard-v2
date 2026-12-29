"""fs read-only integrity-check primitives for the one-shot sweep.

The sweep re-checks artifacts that predate the create/restore gates: it
extracts each backup archive under the decompressed-byte cap and fscks it, and
fscks the on-disk ``current/`` world in place. These two read-only Storage
primitives back that sweep; neither publishes nor mutates ``current`` — they only
report a :class:`WorkingSetReport`. The orchestration (DB health column, audit)
lives in the servers-layer use case; this file pins the Storage side.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.domain.errors import NotFoundError
from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
    CommunityId,
    ServerId,
)
from mc_server_dashboard_api.storage.integrity import region
from tests.storage.helpers import (
    healthy_region_bytes,
    mode_invariant_corrupt_region_bytes,
    new_scope,
    region_targz,
    snapshot_dir,
    tar_stream,
)


async def _publish(
    storage: FsStorage,
    community: CommunityId,
    server: ServerId,
    files: dict[str, bytes],
) -> None:
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(files))
    await storage.commit_snapshot(handle)


async def _put_backup(
    storage: FsStorage,
    community: CommunityId,
    server: ServerId,
    files: dict[str, bytes],
) -> BackupKey:
    async def _stream() -> AsyncIterator[bytes]:
        yield region_targz(files)

    return await storage.put_backup(community, server, _stream())


def _on_first_region_read(
    monkeypatch: pytest.MonkeyPatch, race: Callable[[], None], *, after: bool
) -> None:
    """Run ``race`` once, on the walk's thread, just before or after its first read.

    The walk lists its ``.mca`` files, then reads each one. Before the first read,
    the race lands between the listing and a read; after it, partway through.
    """

    read = region.check_region_file
    pending = [race]

    def _racing(path: Path) -> region.ReasonCode | None:
        if not after and pending:
            pending.pop()()
        verdict = read(path)
        if after and pending:
            pending.pop()()
        return verdict

    monkeypatch.setattr(region, "check_region_file", _racing)


def _publish_as_the_api(
    loop: asyncio.AbstractEventLoop,
    api: FsStorage,
    community: CommunityId,
    server: ServerId,
    files: dict[str, bytes],
) -> None:
    """Publish from the walk's thread through the API's adapter.

    The integrity-sweep CLI and the API are separate processes on one store, so
    each has its own in-process leases: two adapters on one root stand for them.
    The publish reclaims the snapshot it supersedes before it returns.
    """

    publishing = asyncio.run_coroutine_threadsafe(
        _publish(api, community, server, files), loop
    )
    publishing.result(timeout=60)


async def test_check_backup_health_reports_healthy_for_a_sound_archive(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    key = await _put_backup(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )

    report = await storage.check_backup_health(community, server, key)

    assert report.healthy
    assert report.scanned == 1


async def test_check_backup_health_reports_corrupt_for_a_torn_archive(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    key = await _put_backup(
        storage,
        community,
        server,
        {"world/region/r.0.0.mca": mode_invariant_corrupt_region_bytes()},
    )

    report = await storage.check_backup_health(community, server, key)

    assert not report.healthy
    assert len(report.corrupt) == 1


async def test_check_backup_health_cleans_its_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extract-and-fsck leaves no staging behind (idempotent, re-runnable)."""

    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    storage = FsStorage(tmp_path / "store")
    community, server = new_scope()
    key = await _put_backup(
        storage,
        community,
        server,
        {"world/region/r.0.0.mca": mode_invariant_corrupt_region_bytes()},
    )

    await storage.check_backup_health(community, server, key)
    # A second check yields the identical classification with no drift.
    again = await storage.check_backup_health(community, server, key)

    assert not again.healthy
    assert list(temp.iterdir()) == []


async def test_check_backup_health_survives_the_api_sweep_mid_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API's storage sweep cannot remove the CLI's fsck staging.

    The sweep pins only its own process's staging, so a staging under the store's
    ``incoming/`` would be removed mid-walk, and the regions not yet read would
    count as absent: a corrupt backup would come back healthy.
    """

    cli, api = FsStorage(tmp_path), FsStorage(tmp_path)
    community, server = new_scope()
    key = await _put_backup(
        api,
        community,
        server,
        {
            "world/region/r.0.0.mca": healthy_region_bytes(),
            "world/region/r.1.0.mca": mode_invariant_corrupt_region_bytes(),
        },
    )
    _on_first_region_read(monkeypatch, api.sweep, after=True)

    report = await cli.check_backup_health(community, server, key)

    assert len(report.corrupt) == 1


async def test_check_backup_health_unknown_key_raises_not_found(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()

    with pytest.raises(NotFoundError):
        await storage.check_backup_health(community, server, BackupKey("missing"))


async def test_check_current_health_reports_healthy_snapshot(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await _publish(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )

    report = await storage.check_current_health(community, server)

    assert report.healthy


async def test_check_current_health_reports_corrupt_snapshot(tmp_path: Path) -> None:
    """A corrupt published snapshot is flagged without mutating ``current``."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await _publish(
        storage, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    # Tear the published region in place, a corruption no publish gate saw.
    live = snapshot_dir(tmp_path, community, server)
    (live / "world" / "region" / "r.0.0.mca").write_bytes(
        mode_invariant_corrupt_region_bytes()
    )

    report = await storage.check_current_health(community, server)

    assert not report.healthy
    assert len(report.corrupt) == 1
    # The scan is read-only: current still resolves to the same snapshot.
    assert snapshot_dir(tmp_path, community, server) == live


async def test_check_current_health_unpublished_server_raises_not_found(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()

    with pytest.raises(NotFoundError):
        await storage.check_current_health(community, server)


async def test_check_current_health_walks_the_current_a_publish_moved_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An API publish between the walk's listing and a read.

    The CLI's reader lease is invisible to the API, whose publish reclaims the
    listed snapshot. The walk re-reads ``current`` and walks the snapshot it moved
    to.
    """

    cli, api = FsStorage(tmp_path), FsStorage(tmp_path)
    community, server = new_scope()
    await _publish(
        api, community, server, {"world/region/r.0.0.mca": healthy_region_bytes()}
    )
    newer = {
        "world/region/r.0.0.mca": healthy_region_bytes(),
        "world/region/r.1.0.mca": healthy_region_bytes(),
    }
    loop = asyncio.get_running_loop()
    _on_first_region_read(
        monkeypatch,
        lambda: _publish_as_the_api(loop, api, community, server, newer),
        after=False,
    )

    report = await cli.check_current_health(community, server)

    assert report.healthy
    assert report.scanned == 2


async def test_check_current_health_reports_the_current_a_publish_moved_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An API publish after the walk read one region.

    The publish reclaims the snapshot under the walk, whose regions not yet read
    would count as absent. The walk re-reads ``current`` and reports the snapshot
    it moved to.
    """

    cli, api = FsStorage(tmp_path), FsStorage(tmp_path)
    community, server = new_scope()
    world = {
        "world/region/r.0.0.mca": healthy_region_bytes(),
        "world/region/r.1.0.mca": healthy_region_bytes(),
    }
    await _publish(api, community, server, world)
    loop = asyncio.get_running_loop()

    def _publish_then_tear() -> None:
        _publish_as_the_api(loop, api, community, server, world)
        # The publish gate refuses a torn region, so the tear comes after it.
        live = snapshot_dir(tmp_path, community, server)
        (live / "world" / "region" / "r.1.0.mca").write_bytes(
            mode_invariant_corrupt_region_bytes()
        )

    _on_first_region_read(monkeypatch, _publish_then_tear, after=True)

    report = await cli.check_current_health(community, server)

    assert report.scanned == 2
    assert len(report.corrupt) == 1
