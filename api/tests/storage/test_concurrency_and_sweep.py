"""Concurrent publish vs. read, and sweep-never-reclaims-live (STORAGE.md Section 4).

The hydrate stream is generated incrementally, so ``open_hydrate_source`` takes an
active-reader lease on the resolved snapshot; the publish reclaim and the sweep
skip a leased snapshot, and it is reclaimed only once the reader releases
(Section 4.3). The sweep, keyed off the live ``current`` target, never reclaims
authoritative data even with extra orphan snapshots around.
"""

from __future__ import annotations

import asyncio
import functools
import os
import shutil
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from mc_server_dashboard_api.storage.adapters.fs import FsStorage, _as_fs_handle
from mc_server_dashboard_api.storage.domain.errors import SnapshotHandleError
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId,
    RelPath,
    ServerId,
)
from tests.storage.helpers import (
    drain,
    new_scope,
    publish,
    read_tar,
    snapshot_dir,
    tar_stream,
    wait_until_contended,
    watch_lock_contention,
)


# 12 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
async def test_hydrate_lease_survives_publish_then_reclaims_on_release(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"OLD"})
    old_snapshot = snapshot_dir(tmp_path, community, server)

    # Take the first chunk but do NOT drain the stream yet: the first iteration
    # leases the OLD snapshot.
    stream = storage.open_hydrate_source(community, server)
    first_chunk = await stream.__anext__()

    # A concurrent publish flips current to NEW and runs reclaim. Because the OLD
    # snapshot is leased, reclaim skips it and the directory is still on disk.
    await publish(storage, community, server, {"f": b"NEW"})
    assert old_snapshot.exists()  # lease deferred the reclaim

    # The in-flight stream still yields the complete OLD bytes, then releases the
    # lease when it finishes.
    rest = await drain(stream)
    assert read_tar(first_chunk + rest) == {"f": b"OLD"}

    # With the lease released, the next sweep reclaims the superseded OLD snapshot;
    # the live NEW snapshot is untouched.
    storage.sweep()
    assert not old_snapshot.exists()
    new_blob = await drain(storage.open_hydrate_source(community, server))
    assert read_tar(new_blob) == {"f": b"NEW"}


async def test_sweep_never_reclaims_live_snapshot(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"LIVE"})
    live = snapshot_dir(tmp_path, community, server)

    # Drop an unrelated orphan snapshot dir next to the live one.
    orphan = live.parent / "orphan-snapshot"
    orphan.mkdir()
    (orphan / "junk").write_bytes(b"junk")

    storage.sweep()

    assert live.exists()  # live untouched
    assert not orphan.exists()  # orphan reclaimed
    blob = await drain(storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"LIVE"}


async def test_sweep_reclaims_released_staging_after_abort(tmp_path: Path) -> None:
    """Once a transfer is aborted the staging lease is released; a sweep that finds
    any residual incoming/ dir (here re-seeded) reclaims it — the lease only protects
    in-flight, not released, staging."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"LIVE"})

    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"f": b"INFLIGHT"}))
    server_root = snapshot_dir(tmp_path, community, server).parent.parent
    incoming = server_root / "incoming"

    await storage.abort_snapshot(handle)
    # Re-seed a leftover under the (now released) incoming dir to prove the sweep
    # reclaims it now that the lease is gone.
    leftover = incoming / "leftover"
    leftover.mkdir(parents=True, exist_ok=True)
    (leftover / "f").write_bytes(b"x")

    storage.sweep()
    assert not incoming.exists() or not any(incoming.iterdir())


async def test_sweep_reclaims_crash_leftover_staging_with_no_handle(
    tmp_path: Path,
) -> None:
    """Crash leftovers have no in-process handle by definition, so a fresh adapter's
    sweep reclaims them — the lease lives only in the process that began the
    transfer."""

    seeded = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(seeded, community, server, {"f": b"LIVE"})

    # Simulate a crash mid-stage: a staging dir with no live handle (a fresh adapter
    # has an empty active-staging set).
    server_root = snapshot_dir(tmp_path, community, server).parent.parent
    incoming = server_root / "incoming"
    orphan = incoming / "orphan-transfer"
    orphan.mkdir(parents=True, exist_ok=True)
    (orphan / "f").write_bytes(b"PARTIAL")

    recovered = FsStorage(tmp_path)
    recovered.sweep()
    assert not incoming.exists() or not any(incoming.iterdir())
    blob = await drain(recovered.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"LIVE"}


async def _begin_snapshot(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> Callable[[], Coroutine[Any, Any, object]]:
    return functools.partial(storage.begin_snapshot, community, server)


async def _restore_backup(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> Callable[[], Coroutine[Any, Any, object]]:
    await publish(storage, community, server, {"f": b"BACKED-UP"})
    key = await storage.create_backup_from_current(community, server)
    return functools.partial(storage.restore_backup, community, server, key)


async def _first_write_file(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> Callable[[], Coroutine[Any, Any, object]]:
    return functools.partial(
        storage.write_file, community, server, RelPath("f"), b"FIRST"
    )


@pytest.mark.parametrize(
    "prepare",
    [
        pytest.param(_begin_snapshot, id="begin_snapshot"),
        pytest.param(_restore_backup, id="restore_backup"),
        pytest.param(_first_write_file, id="first_write_file"),
    ],
)
async def test_sweep_the_moment_a_staging_dir_appears_leaves_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare: Callable[
        [FsStorage, CommunityId, ServerId],
        Coroutine[Any, Any, Callable[[], Coroutine[Any, Any, object]]],
    ],
) -> None:
    """The sweep removes every unpinned ``incoming/`` entry, so an operation that
    stages a directory there pins it before it creates it. A sweep forced right
    after the directory's creation, before the operation goes on, must leave it.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    operation = await prepare(storage, community, server)

    survived: list[bool] = []
    real_mkdir = Path.mkdir

    def mkdir_then_sweep(self: Path, *args: Any, **kwargs: Any) -> None:
        real_mkdir(self, *args, **kwargs)
        if self.parent.name == "incoming" and not survived:
            storage.sweep()
            survived.append(self.is_dir())

    monkeypatch.setattr(Path, "mkdir", mkdir_then_sweep)
    await operation()

    assert survived == [True]


async def test_sweep_reread_skips_snapshot_made_live_after_pointer_read(
    tmp_path: Path,
) -> None:
    """A publish whose new snapshot appeared in the iteration but whose pointer
    flip lands after the sweep started iterating must not delete the now-live
    snapshot.

    The sweep iterates ``snapshots/`` and per-candidate re-reads the ``current``
    symlink: if it now names the candidate, the candidate is live and is skipped.
    Mirrors ``test_sweep_reread_skips_prefix_made_live_after_pointer_read`` in
    test_object_specifics.py.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"OLD"})
    old_snapshot = snapshot_dir(tmp_path, community, server)
    server_root = old_snapshot.parent.parent

    # Simulate a concurrent publisher at AFTER_MOVE stage: a fresh snapshot dir
    # exists under snapshots/ but ``current`` still points at the OLD one. The name
    # sorts after the live OLD snapshot so the sweep encounters OLD first.
    new_snap_dir = server_root / "snapshots" / "zzz-concurrent-new"
    new_snap_dir.mkdir(parents=True)
    (new_snap_dir / "f").write_bytes(b"NEW")

    # Subclass that flips the pointer on the FIRST _live_snapshot_name call (models
    # the publish flip landing after the iteration started but before the guard
    # re-reads for the NEW candidate).
    reads = {"n": 0}

    class _FlipOnFirstRead(FsStorage):
        def _live_snapshot_name(self, sr: Path) -> str | None:
            result = super()._live_snapshot_name(sr)
            if sr == server_root:
                reads["n"] += 1
                if reads["n"] == 1:
                    # Perform the atomic flip: current -> zzz-concurrent-new.
                    link = sr / "current"
                    tmp_link = sr / ".current.flip"
                    os.symlink(
                        os.path.join("snapshots", "zzz-concurrent-new"), tmp_link
                    )
                    os.replace(tmp_link, link)
            return result

    flipping = _FlipOnFirstRead(tmp_path)
    flipping.sweep()

    # The guard must have re-read the pointer at least twice (once per candidate).
    assert reads["n"] >= 2, "the guard must re-read the pointer per candidate"
    # The just-made-live snapshot survived the sweep.
    assert new_snap_dir.exists()
    assert (new_snap_dir / "f").read_bytes() == b"NEW"
    # open_hydrate_source reads the NEW content through the flipped pointer.
    blob = await drain(flipping.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"NEW"}

    # The now-superseded OLD snapshot is reclaimed by a follow-up sweep with no
    # concurrent publisher.
    FsStorage(tmp_path).sweep()
    assert not old_snapshot.exists()


async def test_hydrate_reader_rereads_current_when_reclaim_lands_in_lease_gap(
    tmp_path: Path,
) -> None:
    """A concurrent restore flips+reclaims in the window between resolving
    ``current`` and leasing it. The reader must re-verify and
    converge on the NEW snapshot rather than reading from a reclaimed path."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"OLD"})

    old_snapshot = snapshot_dir(tmp_path, community, server)
    server_root = old_snapshot.parent.parent

    # Seed the new snapshot on disk and prepare the flip+reclaim that a
    # concurrent restore would perform.
    new_snap_dir = server_root / "snapshots" / "new-snap"
    new_snap_dir.mkdir(parents=True)
    (new_snap_dir / "f").write_bytes(b"NEW")

    call_count = {"n": 0}
    original_current_dir = FsStorage._current_dir

    def _racing_current_dir(self: FsStorage, cid: object, sid: object) -> Path:
        call_count["n"] += 1
        result = original_current_dir(self, cid, sid)  # type: ignore[arg-type]
        if call_count["n"] == 1:
            # Simulate the concurrent restore: flip the pointer and reclaim old.
            link = server_root / "current"
            tmp_link = server_root / ".current.race"
            os.symlink(os.path.join("snapshots", "new-snap"), tmp_link)
            os.replace(tmp_link, link)
            import shutil

            shutil.rmtree(old_snapshot)
        return result

    storage._current_dir = _racing_current_dir.__get__(storage, FsStorage)  # type: ignore[method-assign]

    blob = await drain(storage.open_hydrate_source(community, server))
    assert read_tar(blob) == {"f": b"NEW"}


async def test_file_stream_rereads_current_when_reclaim_lands_in_lease_gap(
    tmp_path: Path,
) -> None:
    """Same as hydrate but for open_file_stream: a concurrent
    restore in the resolve-lease gap must not yield a stale/deleted file."""

    from mc_server_dashboard_api.storage.domain.value_objects import RelPath

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"OLD"})

    old_snapshot = snapshot_dir(tmp_path, community, server)
    server_root = old_snapshot.parent.parent

    new_snap_dir = server_root / "snapshots" / "new-snap"
    new_snap_dir.mkdir(parents=True)
    (new_snap_dir / "f").write_bytes(b"NEW")

    call_count = {"n": 0}
    original_current_dir = FsStorage._current_dir

    def _racing_current_dir(self: FsStorage, cid: object, sid: object) -> Path:
        call_count["n"] += 1
        result = original_current_dir(self, cid, sid)  # type: ignore[arg-type]
        if call_count["n"] == 1:
            link = server_root / "current"
            tmp_link = server_root / ".current.race"
            os.symlink(os.path.join("snapshots", "new-snap"), tmp_link)
            os.replace(tmp_link, link)
            import shutil

            shutil.rmtree(old_snapshot)
        return result

    storage._current_dir = _racing_current_dir.__get__(storage, FsStorage)  # type: ignore[method-assign]

    blob = await drain(storage.open_file_stream(community, server, RelPath("f")))
    assert blob == b"NEW"


async def test_read_file_survives_concurrent_publish_reclaim(
    tmp_path: Path,
) -> None:
    """read_file must not raise FileNotFoundError when a concurrent publish flips
    and reclaims the old snapshot between resolve and read_bytes."""

    from mc_server_dashboard_api.storage.domain.value_objects import RelPath

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"OLD"})

    old_snapshot = snapshot_dir(tmp_path, community, server)
    server_root = old_snapshot.parent.parent

    new_snap_dir = server_root / "snapshots" / "new-snap"
    new_snap_dir.mkdir(parents=True)
    (new_snap_dir / "f").write_bytes(b"NEW")

    call_count = {"n": 0}
    original_current_dir = FsStorage._current_dir

    def _racing_current_dir(self: FsStorage, cid: object, sid: object) -> Path:
        call_count["n"] += 1
        result = original_current_dir(self, cid, sid)  # type: ignore[arg-type]
        if call_count["n"] == 1:
            # Simulate concurrent publish: flip pointer and reclaim old snapshot.
            link = server_root / "current"
            tmp_link = server_root / ".current.race"
            os.symlink(os.path.join("snapshots", "new-snap"), tmp_link)
            os.replace(tmp_link, link)
            import shutil

            shutil.rmtree(old_snapshot)
        return result

    storage._current_dir = _racing_current_dir.__get__(storage, FsStorage)  # type: ignore[method-assign]

    content = await storage.read_file(community, server, RelPath("f"))
    assert content == b"NEW"


async def test_list_dir_survives_concurrent_publish_reclaim(
    tmp_path: Path,
) -> None:
    """list_dir must not raise FileNotFoundError when a concurrent publish flips
    and reclaims the old snapshot between resolve and iterdir."""

    from mc_server_dashboard_api.storage.domain.value_objects import RelPath

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"sub/a": b"A", "sub/b": b"B"})

    old_snapshot = snapshot_dir(tmp_path, community, server)
    server_root = old_snapshot.parent.parent

    new_snap_dir = server_root / "snapshots" / "new-snap"
    new_snap_dir.mkdir(parents=True)
    sub = new_snap_dir / "sub"
    sub.mkdir()
    (sub / "a").write_bytes(b"A2")
    (sub / "b").write_bytes(b"B2")

    call_count = {"n": 0}
    original_current_dir = FsStorage._current_dir

    def _racing_current_dir(self: FsStorage, cid: object, sid: object) -> Path:
        call_count["n"] += 1
        result = original_current_dir(self, cid, sid)  # type: ignore[arg-type]
        if call_count["n"] == 1:
            link = server_root / "current"
            tmp_link = server_root / ".current.race"
            os.symlink(os.path.join("snapshots", "new-snap"), tmp_link)
            os.replace(tmp_link, link)
            import shutil

            shutil.rmtree(old_snapshot)
        return result

    storage._current_dir = _racing_current_dir.__get__(storage, FsStorage)  # type: ignore[method-assign]

    entries = await storage.list_dir(community, server, RelPath("sub"))
    names = sorted(e.name for e in entries)
    assert names == ["a", "b"]


# 14 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(14 * 10 + 30)
async def test_retain_file_version_survives_concurrent_publish_reclaim(
    tmp_path: Path,
) -> None:
    """The per-server lock in _retain_file_version serializes against a
    concurrent publish whose post-flip GC would otherwise delete the resolved
    snapshot between is_file() and _capture_version.

    Coordination: retain signals it has entered the critical section (past
    is_file) and holds there. The publish starts only once retain has provably
    arrived, and retain is released only once the publish has found the server
    lock held, so the race is exercised on every run. Without the lock, the
    publish would finish without waiting for it and rmtree the source the held
    retain is about to stat/hash."""

    import threading

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"OLD"})
    contended = watch_lock_contention(storage, community, server)

    retain_entered = threading.Event()
    resume = threading.Event()

    original_matches = FsStorage._matches_newest_version

    def _hold_in_critical_section(
        self: FsStorage, versions: object, source: object
    ) -> str | None:
        # Retain is past is_file() and about to stat/hash source. No timeout:
        # the test releases the hold on every path.
        retain_entered.set()
        resume.wait()
        return original_matches(self, versions, source)  # type: ignore[arg-type]

    storage._matches_newest_version = _hold_in_critical_section.__get__(  # type: ignore[method-assign]
        storage, FsStorage
    )

    retain = asyncio.create_task(
        storage.retain_file_version(community, server, RelPath("f"))
    )
    try:
        # A late retain fails here; the publish must not start before it arrives.
        assert await asyncio.to_thread(retain_entered.wait, 10), (
            "retain never reached its critical section"
        )
        publishing = asyncio.create_task(
            publish(storage, community, server, {"f": b"NEW"})
        )
        # 120 s: the publish stages and writes its snapshot (real I/O) first.
        await wait_until_contended(publishing, contended, timeout=120)
    finally:
        resume.set()
    await retain
    await publishing


async def test_backup_pack_survives_concurrent_publish_reclaim(
    tmp_path: Path,
) -> None:
    """A concurrent publish during the backup pack must not destroy the source.

    Without a reader lease, the concurrent publish flips ``current`` and rmtrees
    the old snapshot (the backup source), yielding either a FileNotFoundError or
    a silently incomplete archive recorded HEALTHY.
    """

    import gzip
    import io
    import shutil
    import tarfile

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"OLD"})
    old_snapshot = snapshot_dir(tmp_path, community, server)
    server_root = old_snapshot.parent.parent

    # Monkeypatch _write_backup_archive to simulate a concurrent publish mid-pack:
    # flip the pointer to a new snapshot and rmtree the old one.
    original_write = FsStorage._write_backup_archive

    def _racing_write(
        source: Path, archive: Path, max_bytes: int, max_entries: int
    ) -> Path:
        # Create a new snapshot and flip current to it.
        new_snap = server_root / "snapshots" / "new-snap"
        new_snap.mkdir(parents=True, exist_ok=True)
        (new_snap / "f").write_bytes(b"NEW")
        link = server_root / "current"
        tmp_link = server_root / ".current.race"
        os.symlink(os.path.join("snapshots", "new-snap"), tmp_link)
        os.replace(tmp_link, link)
        # Reclaim the old snapshot if it is not leased.
        if not storage._is_leased(old_snapshot):
            shutil.rmtree(old_snapshot)
        # Now proceed with the original write from `source`.
        return original_write(source, archive, max_bytes, max_entries)

    storage._write_backup_archive = staticmethod(_racing_write)  # type: ignore[method-assign]

    key = await storage.create_backup_from_current(community, server)

    # The backup must contain the complete OLD content (the leased snapshot).
    archive = (
        tmp_path
        / "communities"
        / str(community.value)
        / "servers"
        / str(server.value)
        / "backups"
        / f"{key.value}.tar.gz"
    )
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(archive.read_bytes()))) as tar:
        handle = tar.extractfile("f")
        assert handle is not None
        assert handle.read() == b"OLD"


# 11 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(11 * 10 + 30)
async def test_backup_stream_that_has_begun_survives_a_delete(tmp_path: Path) -> None:
    """A delete after the first chunk cannot shorten the archive stream.

    ``backup_size`` and ``open_backup`` locate the archive independently, so the
    download route begins the stream before it declares the probed size as
    ``Content-Length``. That is only worth doing if beginning the stream pins what
    it serves, which on a filesystem it does: the generator holds an open
    descriptor, and unlinking the path leaves the inode readable to it. The rest
    of the bytes therefore still arrive, and the declared length still matches
    them. A ranged read declares a length derived from the same probe and is
    pinned the same way.

    The other side of the window — a delete landing BEFORE the first chunk — is
    the Port's own miss, pinned by ``test_backup_deleted_after_open_is_not_found``;
    beginning the stream early is what puts it back where a status can be chosen.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    # Incompressible, and larger than the stream's chunk size, so the archive
    # really does take more than one read — otherwise the first chunk is the whole
    # body and the delete lands after the last byte, proving nothing. Staged with
    # coarse chunks so the multi-MiB spool write does not dominate.
    await publish(
        storage,
        community,
        server,
        {"world/level.dat": os.urandom(2 << 20)},
        chunk=1024 * 1024,
    )

    for ranged in (False, True):
        key = await storage.create_backup_from_current(community, server)
        size = await storage.backup_size(community, server, key)
        served = (0, size - 1) if ranged else None
        stream = storage.open_backup(community, server, key, byte_range=served)

        first = await anext(stream)
        assert len(first) < size, "the archive must take more than one read"
        await storage.delete_backup(community, server, key)

        assert len(first) + len(await drain(stream)) == size, f"range {served}"


async def test_check_current_health_survives_concurrent_publish_reclaim(
    tmp_path: Path,
) -> None:
    """check_current_health must hold a lease so the walk sees a consistent dir.

    Without a lease, a concurrent publish deletes the snapshot directory
    mid-walk, yielding a false-healthy report with scanned=0. The walk then
    re-reads ``current`` and reports the snapshot it moved to.
    """

    import shutil
    from unittest.mock import patch

    from mc_server_dashboard_api.storage.adapters import fs as _fs_mod
    from mc_server_dashboard_api.storage.integrity.region import (
        WorkingSetReport,
        check_working_set,
    )
    from tests.storage.helpers import mode_invariant_corrupt_region_bytes

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    # Publish valid content first, then inject a corrupt region into the snapshot.
    await publish(storage, community, server, {"f": b"VALID"})
    snap = snapshot_dir(tmp_path, community, server)
    region_dir = snap / "world" / "region"
    region_dir.mkdir(parents=True, exist_ok=True)
    (region_dir / "r.0.0.mca").write_bytes(mode_invariant_corrupt_region_bytes())

    server_root = snap.parent.parent

    # Monkeypatch check_working_set in the fs module to simulate a concurrent
    # publish: flip the pointer to a new snapshot and rmtree the old one (only
    # if the old snapshot is not leased, mirroring the real publish reclaim logic).
    survived: list[bool] = []

    def _racing_check(root: Path) -> WorkingSetReport:
        if root == snap:
            # Create a new snapshot with healthy content and flip current to it.
            new_snap = server_root / "snapshots" / "new-snap"
            new_snap.mkdir(parents=True, exist_ok=True)
            (new_snap / "f").write_bytes(b"HEALTHY")
            link = server_root / "current"
            tmp_link = server_root / ".current.race"
            os.symlink(os.path.join("snapshots", "new-snap"), tmp_link)
            os.replace(tmp_link, link)
            # Reclaim the old snapshot only if not leased (mirrors real publish).
            if not storage._is_leased(snap):
                shutil.rmtree(snap)
            survived.append(snap.is_dir())
        return check_working_set(root)

    with patch.object(_fs_mod, "check_working_set", _racing_check):
        report = await storage.check_current_health(community, server)

    # The lease kept the OLD snapshot whole while the walk read it.
    assert survived == [True]
    # The report is the new snapshot's, which holds no region.
    assert report.scanned == 0


_PUBLISHED = {"f": b"v1", "d/g": b"g"}
_COMMITTED = {"f": b"v2", "d/g": b"g"}

_Waiter = Callable[[FsStorage, CommunityId, ServerId], Coroutine[Any, Any, object]]


async def _settled_generation(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> object:
    return await storage.settled_generation(community, server)


async def _hydrate(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> object:
    return read_tar(await drain(storage.open_hydrate_source(community, server)))


async def _upload_whose_staging_vanished(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> object:
    # The vanished staging asks the server lock whether a prune ran.
    handle = await storage.begin_snapshot(community, server)
    transfer_id = _as_fs_handle(handle).transfer_id
    shutil.rmtree(storage._staging_dir(community, server, transfer_id))
    await storage.write_snapshot(handle, tar_stream({"f": b"x"}), expected_base=1)
    return None


async def _second_commit(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> object:
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(_COMMITTED))
    return await storage.commit_snapshot(handle)


async def _restore(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> object:
    key = await storage.create_backup_from_current(community, server)
    await storage.restore_backup(community, server, key)
    return await storage.current_generation(community, server)


async def _retain(
    storage: FsStorage, community: CommunityId, server: ServerId
) -> object:
    # A captured version's id is fresh each run; that one was captured is fixed.
    return (
        await storage.retain_file_version(community, server, RelPath("f")) is not None
    )


_LOCK_WAITERS = [
    pytest.param(_settled_generation, 2, id="settled_generation"),
    pytest.param(_second_commit, 3, id="commit_snapshot"),
    pytest.param(_restore, 3, id="restore_backup"),
    pytest.param(_hydrate, _COMMITTED, id="open_hydrate_source"),
    pytest.param(
        _upload_whose_staging_vanished, SnapshotHandleError, id="pruned_generation"
    ),
    pytest.param(
        lambda st, c, s: st.write_file(c, s, RelPath("f"), b"edit"),
        None,
        id="write_file",
    ),
    pytest.param(
        lambda st, c, s: st.delete_file(c, s, RelPath("f")), None, id="delete_file"
    ),
    pytest.param(
        lambda st, c, s: st.delete_dir(c, s, RelPath("d")), None, id="delete_dir"
    ),
    pytest.param(
        lambda st, c, s: st.rename_file(c, s, RelPath("f"), RelPath("f2")),
        None,
        id="rename_file",
    ),
    pytest.param(
        lambda st, c, s: st.rename_dir(c, s, RelPath("d"), RelPath("d2")),
        None,
        id="rename_dir",
    ),
    pytest.param(lambda st, c, s: st.make_dir(c, s, RelPath("n")), None, id="make_dir"),
    pytest.param(_retain, True, id="retain_file_version"),
    pytest.param(
        lambda st, c, s: st.prune_to_final_snapshot(c, s),
        None,
        id="prune_to_final_snapshot",
    ),
]


# 26 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(26 * 10 + 30)
@pytest.mark.parametrize(("waiter", "expected"), _LOCK_WAITERS)
async def test_lock_waiter_leaves_the_executor_to_a_publish_fence(
    tmp_path: Path, waiter: _Waiter, expected: object
) -> None:
    # A publish holds the server lock on an executor thread
    # while its fence runs on the loop, and the fence can need the executor itself
    # (the assignment lookup's DB reconnect resolves its host via
    # loop.getaddrinfo). A caller waiting for that lock must not hold the remaining
    # executor capacity, or neither the publish nor the waiter ever finishes.
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(executor)
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, _PUBLISHED)
    contended = watch_lock_contention(storage, community, server)
    in_fence, release = asyncio.Event(), asyncio.Event()
    starved: list[bool] = []

    async def _fence_needing_the_executor() -> bool:
        in_fence.set()
        await release.wait()
        try:
            await asyncio.wait_for(loop.run_in_executor(None, lambda: None), 5)
        except TimeoutError:
            # Refuse, so the commit drops the lock and the test can fail cleanly.
            starved.append(True)
            return False
        return True

    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(_COMMITTED))
    commit = asyncio.create_task(
        storage.commit_snapshot(handle, publisher_fence=_fence_needing_the_executor)
    )
    # The bounds below only keep a hung run finite, so they are generous for a
    # loaded host's fsyncs. The fence's own bound is what detects the starvation.
    try:
        await asyncio.wait_for(in_fence.wait(), 60)
        waiting = asyncio.create_task(waiter(storage, community, server))
        await wait_until_contended(waiting, contended, timeout=60)
    finally:
        release.set()

    try:
        # 120 s, as other completion bounds after a release: both the commit and
        # the waiter still have their fsyncs to run.
        committed, waited = await asyncio.wait_for(
            asyncio.gather(commit, waiting, return_exceptions=True), 120
        )
    finally:
        executor.shutdown(wait=False)
    assert starved == [], "the fence found no free executor thread"
    assert committed == 2
    outcome = type(waited) if isinstance(waited, BaseException) else waited
    assert outcome == expected
