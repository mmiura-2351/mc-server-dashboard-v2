"""Crash-safety at every Section 4.3 publish crash point (STORAGE.md Section 4).

For each named publish phase we inject a simulated process kill (the failure
seam) and assert the invariant that anchors the whole table:

    ``current`` always resolves to ONE COMPLETE snapshot — never absent, never
    partial.

Then we run the idempotent startup sweep and assert it reclaims the orphan a
crash left behind without ever touching the live snapshot, and that a second
sweep is a no-op (recovery is idempotent).
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path, PurePosixPath

import pytest

from mc_server_dashboard_api.storage.adapters.failure_seam import (
    CrashAt,
    FailureSeam,
    InjectedCrash,
    PublishPhase,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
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
)


async def _seed_initial(
    tmp_path: Path, community: CommunityId, server: ServerId
) -> None:
    """Publish a first complete snapshot so a crash has a prior state to fall to."""

    storage = FsStorage(tmp_path)
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"f": b"OLD"}))
    await storage.commit_snapshot(handle)


async def _assert_current_resolves_complete(
    tmp_path: Path,
    community: CommunityId,
    server: ServerId,
    expected_one_of: list[dict[str, bytes]],
) -> None:
    """current must resolve to a directory whose content equals one complete state."""

    storage = FsStorage(tmp_path)
    blob = await drain(storage.open_hydrate_source(community, server))
    assert read_tar(blob) in expected_one_of


# The publish-phase crash points from the Section 4.3 fs/remote-fs column. For
# AFTER_STAGE / AFTER_MOVE / (flip not yet done) current must still be OLD; for
# AFTER_FLIP / AFTER_FSYNC current is already NEW (the flip is the atomic point).
_BEFORE_FLIP = [PublishPhase.AFTER_STAGE, PublishPhase.AFTER_MOVE]
_AFTER_FLIP = [PublishPhase.AFTER_FLIP, PublishPhase.AFTER_FSYNC]

OLD = {"f": b"OLD"}
NEW = {"f": b"NEW"}


@pytest.mark.parametrize("phase", _BEFORE_FLIP)
async def test_crash_before_flip_keeps_old_snapshot_live(
    tmp_path: Path, phase: PublishPhase
) -> None:
    community, server = new_scope()
    await _seed_initial(tmp_path, community, server)
    old_live = snapshot_dir(tmp_path, community, server)

    crashed = FsStorage(tmp_path, failure_seam=CrashAt(phase))
    handle = await crashed.begin_snapshot(community, server)
    await crashed.write_snapshot(handle, tar_stream(NEW))
    with pytest.raises(InjectedCrash):
        await crashed.commit_snapshot(handle)

    # Invariant: current still resolves to the OLD complete snapshot.
    assert snapshot_dir(tmp_path, community, server) == old_live
    await _assert_current_resolves_complete(tmp_path, community, server, [OLD])


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("phase", _AFTER_FLIP)
async def test_crash_after_flip_keeps_new_snapshot_live(
    tmp_path: Path, phase: PublishPhase
) -> None:
    community, server = new_scope()
    await _seed_initial(tmp_path, community, server)

    crashed = FsStorage(tmp_path, failure_seam=CrashAt(phase))
    handle = await crashed.begin_snapshot(community, server)
    await crashed.write_snapshot(handle, tar_stream(NEW))
    with pytest.raises(InjectedCrash):
        await crashed.commit_snapshot(handle)

    # Invariant: the flip already happened, so current resolves to NEW complete.
    await _assert_current_resolves_complete(tmp_path, community, server, [NEW])


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
@pytest.mark.parametrize("phase", _BEFORE_FLIP + _AFTER_FLIP)
async def test_sweep_reclaims_orphan_after_crash_idempotently(
    tmp_path: Path, phase: PublishPhase
) -> None:
    community, server = new_scope()
    await _seed_initial(tmp_path, community, server)

    crashed = FsStorage(tmp_path, failure_seam=CrashAt(phase))
    handle = await crashed.begin_snapshot(community, server)
    await crashed.write_snapshot(handle, tar_stream(NEW))
    with pytest.raises(InjectedCrash):
        await crashed.commit_snapshot(handle)

    recovered = FsStorage(tmp_path)
    live_before_sweep = snapshot_dir(tmp_path, community, server)

    recovered.sweep()

    # The live snapshot survives the sweep (never reclaimed).
    assert snapshot_dir(tmp_path, community, server) == live_before_sweep
    server_root = live_before_sweep.parent.parent
    # Exactly one snapshot remains: the live one. Orphans are gone.
    assert [p.name for p in (server_root / "snapshots").iterdir()] == [
        live_before_sweep.name
    ]
    # Staging is gone.
    incoming = server_root / "incoming"
    assert not incoming.exists() or not any(incoming.iterdir())

    # Idempotent: a second sweep changes nothing and the data is still readable.
    recovered.sweep()
    assert snapshot_dir(tmp_path, community, server) == live_before_sweep
    blob = await drain(recovered.open_hydrate_source(community, server))
    assert read_tar(blob) in [OLD, NEW]


async def test_sweep_on_empty_root_is_noop(tmp_path: Path) -> None:
    FsStorage(tmp_path).sweep()  # no communities/ yet; must not raise


async def test_first_publish_crash_leaves_no_current(tmp_path: Path) -> None:
    """A crash during the very first publish (no prior snapshot) leaves current absent.

    The invariant tolerates this: current is absent only when nothing was ever
    published. The sweep then clears the orphan and the next publish succeeds.
    """

    community, server = new_scope()
    crashed = FsStorage(tmp_path, failure_seam=CrashAt(PublishPhase.AFTER_MOVE))
    handle = await crashed.begin_snapshot(community, server)
    await crashed.write_snapshot(handle, tar_stream(NEW))
    with pytest.raises(InjectedCrash):
        await crashed.commit_snapshot(handle)

    recovered = FsStorage(tmp_path)
    recovered.sweep()
    server_root = (
        tmp_path / "communities" / str(community.value) / "servers" / str(server.value)
    )
    assert not (server_root / "current").exists()
    assert list((server_root / "snapshots").iterdir()) == []

    # A fresh publish recovers cleanly.
    handle = await recovered.begin_snapshot(community, server)
    await recovered.write_snapshot(handle, tar_stream(NEW))
    await recovered.commit_snapshot(handle)
    blob = await drain(recovered.open_hydrate_source(community, server))
    assert read_tar(blob) == NEW


def _prune_server_root(
    tmp_path: Path, community: CommunityId, server: ServerId
) -> Path:
    return (
        tmp_path / "communities" / str(community.value) / "servers" / str(server.value)
    )


class _DiskLog:
    """Record the fsyncs, renames and removals under a server's root, in order.

    An event is ``(kind, path, size)``. ``kind`` is ``fsync``, ``rename`` (by
    destination, for ``os.replace`` and ``os.rename``), ``unlink`` or ``rmtree``.
    ``path`` is relative to the server root, which is ``.``. ``size`` is a file's
    size when it is fsynced, so bytes still in a write buffer show as a short
    fsync, and ``None`` for anything else. The real calls still run.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.events: list[tuple[str, str, int | None]] = []
        self._root = root.resolve()
        real_fsync = os.fsync
        real_replace = os.replace
        real_rename = os.rename
        real_unlink = os.unlink
        real_rmtree = shutil.rmtree

        def fsync(fd: int) -> None:
            info = os.fstat(fd)
            size = None if stat.S_ISDIR(info.st_mode) else info.st_size
            self._add("fsync", os.readlink(f"/proc/self/fd/{fd}"), size)
            real_fsync(fd)

        def replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            real_replace(src, dst)
            self._add("rename", dst)

        def rename(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            real_rename(src, dst)
            self._add("rename", dst)

        def unlink(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
            real_unlink(path, dir_fd=dir_fd)
            # ``shutil.rmtree`` unlinks by name under a directory fd; it is
            # recorded once, as the rmtree.
            if dir_fd is None:
                self._add("unlink", path)

        def rmtree(path: str | os.PathLike[str], ignore_errors: bool = False) -> None:
            real_rmtree(path, ignore_errors=ignore_errors)
            self._add("rmtree", path)

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(os, "rename", rename)
        monkeypatch.setattr(os, "unlink", unlink)
        monkeypatch.setattr(shutil, "rmtree", rmtree)

    def _add(
        self, kind: str, path: str | os.PathLike[str], size: int | None = None
    ) -> None:
        self.events.append((kind, os.path.relpath(path, self._root), size))

    def index(self, kind: str, pattern: str, after: int = -1) -> int:
        """The first ``kind`` event past event ``after`` whose path matches the
        glob ``pattern``; the test fails when there is none."""

        for at, (event_kind, path, _size) in enumerate(self.events):
            if at > after and event_kind == kind and fnmatch.fnmatchcase(path, pattern):
                return at
        raise AssertionError(
            f"no {kind} of {pattern!r} after event {after}: {self.events}"
        )

    def in_order(self, *steps: tuple[str, str]) -> list[int]:
        """The ``(kind, pattern)`` events of ``steps``, each after the one before."""

        found: list[int] = []
        for kind, pattern in steps:
            found.append(self.index(kind, pattern, after=found[-1] if found else -1))
        return found

    def size(self, at: int) -> int | None:
        return self.events[at][2]

    def staged_fsyncs(self, before: int) -> set[str]:
        """The paths fsynced under a staging directory, ``incoming/<name>``,
        before event ``before``, relative to that directory."""

        return {
            "/".join(path.split("/")[2:]) or "."
            for kind, path, _size in self.events[:before]
            if kind == "fsync" and path.startswith("incoming/")
        }


# 12 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
async def test_prune_retry_after_crash_keeps_final_and_finishes_gc(
    tmp_path: Path,
) -> None:
    # Crash-retry: the prune unlinks the ``current`` symlink once
    # final.tar.gz is durable, so a crash AFTER the unlink but before the
    # tree GC leaves: final present + no current symlink + a leftover snapshots/
    # tree. The retried DeleteServer must finish the GC WITHOUT re-packing, so it
    # never overwrites the good final.tar.gz with a partial pack from the leftover.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)

    # First attempt completes the durable part (final written, current unlinked).
    await storage.prune_to_final_snapshot(community, server)
    server_root = _prune_server_root(tmp_path, community, server)
    final = server_root / "final.tar.gz"
    good_bytes = final.read_bytes()
    assert read_tar(good_bytes) == NEW
    assert not (server_root / "current").exists()

    # Simulate a crash that left the tree GC unfinished: a stray snapshots/ tree and
    # a leaked ``.final.*.tmp`` spool survive. The current symlink stays absent (it
    # is unlinked before any GC).
    stale = server_root / "snapshots" / "dead"
    stale.mkdir(parents=True)
    (stale / "level.dat").write_bytes(b"stale")
    leaked_tmp = server_root / ".final.deadbeef.tmp"
    leaked_tmp.write_bytes(b"junk")
    # The spool is left young: a retry within the hour must still reclaim it, as no
    # live prune can own it while this prune holds the server lock.

    # The retry takes the no-current branch: GC completes, the leaked tmp is swept,
    # final is byte-for-byte untouched (no partial re-pack), nothing republished.
    await storage.prune_to_final_snapshot(community, server)
    assert final.read_bytes() == good_bytes
    assert read_tar(final.read_bytes()) == NEW
    assert not (server_root / "snapshots").exists()
    assert not (server_root / "current").exists()
    assert not leaked_tmp.exists()
    assert not list(server_root.glob(".final.*.tmp"))


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
async def test_prune_reclaims_young_crash_left_final_spool_while_packing(
    tmp_path: Path,
) -> None:
    # A crash mid-pack leaves a ``.final.*.tmp`` and keeps ``current``, so the
    # retried DeleteServer packs again. The leftover is young, yet no live prune
    # can own it while this one holds the server lock, so it must go; nothing
    # else would ever reclaim it once the server is deleted.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)
    server_root = _prune_server_root(tmp_path, community, server)
    leaked_tmp = server_root / ".final.deadbeef.tmp"
    leaked_tmp.write_bytes(b"junk")

    await storage.prune_to_final_snapshot(community, server)

    assert not list(server_root.glob(".final.*.tmp"))
    assert read_tar((server_root / "final.tar.gz").read_bytes()) == NEW


# 12 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
async def test_prune_never_removes_a_live_prunes_spool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The prune reclaims ``.final.*.tmp`` spools without an age guard,
    # so it must never reach one a prune is still filling: neither its own nor a
    # concurrent prune's. The first prune is held mid-pack while a second prune of
    # the same server is started; the first's spool must survive until it is
    # renamed into place.
    import asyncio
    import threading

    import mc_server_dashboard_api.storage.adapters.fs as fs_module

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)
    server_root = _prune_server_root(tmp_path, community, server)

    entered = threading.Event()
    release = threading.Event()
    spool_present: list[bool] = []
    real_write_tar_gz = fs_module._write_tar_gz

    def gated_write_tar_gz(
        directory: Path,
        archive: Path,
        max_bytes: int | None = None,
        on_member: Callable[[str], None] | None = None,
    ) -> None:
        spool_present.append(archive.exists())
        entered.set()
        release.wait(timeout=10)
        spool_present.append(archive.exists())
        real_write_tar_gz(directory, archive, max_bytes, on_member=on_member)

    monkeypatch.setattr(fs_module, "_write_tar_gz", gated_write_tar_gz)

    # Observe the server-lock attempts so the test knows the second prune actually
    # found the lock held, instead of guessing with a sleep.
    contended = threading.Event()
    real_run_if_unlocked = storage._run_if_unlocked

    def observed_run_if_unlocked(
        community_id: CommunityId,
        server_id: ServerId,
        work: Callable[[], object],
    ) -> object:
        outcome = real_run_if_unlocked(community_id, server_id, work)
        if outcome is fs_module._LockHeld.LOCK_HELD:
            contended.set()
        return outcome

    monkeypatch.setattr(storage, "_run_if_unlocked", observed_run_if_unlocked)

    first = asyncio.create_task(storage.prune_to_final_snapshot(community, server))
    second: asyncio.Task[None] | None = None
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        second = asyncio.create_task(storage.prune_to_final_snapshot(community, server))
        assert await asyncio.to_thread(contended.wait, 10)
        assert not second.done()
    finally:
        release.set()
    await first
    assert second is not None
    await second

    assert spool_present == [True, True]
    assert read_tar((server_root / "final.tar.gz").read_bytes()) == NEW
    assert not list(server_root.glob(".final.*.tmp"))


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
async def test_prune_fsyncs_final_before_unlinking_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Durability ordering: final.tar.gz must be made durable BEFORE the
    # generation advances and the ``current`` symlink is unlinked, or a power cut
    # could commit the unlink/GC while the tar's data blocks were never flushed,
    # destroying the only re-packable source and leaving a torn final. A torn-final
    # power-loss is not reproducible in-process, so we instead assert the ordering
    # by path: the tmp tar's fsync, its rename to final.tar.gz, then the server_root
    # fsync that makes the rename durable, all before the generation's rename and
    # the unlink. The marker's write fsyncs a file and server_root too, so a check
    # that only asks for some fsync before the unlink passes on the marker alone.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)
    log = _DiskLog(monkeypatch, _prune_server_root(tmp_path, community, server))

    await storage.prune_to_final_snapshot(community, server)

    log.in_order(
        ("fsync", ".final.*.tmp"),
        ("rename", "final.tar.gz"),
        ("fsync", "."),
        ("rename", "generation"),
        ("unlink", "current"),
    )


# 12 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
async def test_prune_advances_generation_marker(tmp_path: Path) -> None:
    # The prune advances the generation instead of dropping its marker,
    # so a row that survives a failed delete commit never reads a lower generation
    # than a Worker may hold. The working-set tree still goes, and with ``current``
    # gone the publisher claim is dropped (no Worker produced the pruned store).
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle, publisher="worker-a")
    server_root = _prune_server_root(tmp_path, community, server)
    before = await storage.current_generation(community, server)

    await storage.prune_to_final_snapshot(community, server)

    assert (server_root / "final.tar.gz").exists()
    assert await storage.current_generation(community, server) > before
    assert await storage.current_publisher(community, server) is None
    assert not (server_root / "snapshots").exists()
    assert not (server_root / "current").exists()


async def test_create_backup_fsyncs_archive_before_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Single-file write discipline: create_backup_from_current must pack into a
    # temp sibling, fsync the tar's data blocks, THEN rename it into ``<key>.tar.gz``,
    # then fsync the directory — so a power cut never leaves a torn archive listed as a
    # normal backup. A torn-archive power-loss is not reproducible in-process, so we
    # assert the ordering: the temp-file fsync precedes the rename onto the final
    # ``.tar.gz`` path, and the directory fsync follows it. fds are classified by type
    # (``stat.S_ISDIR``) so the dir fsync can't masquerade as the file fsync.
    import os
    import stat as stat_module

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)

    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        is_dir = stat_module.S_ISDIR(os.fstat(fd).st_mode)
        events.append("fsync-dir" if is_dir else "fsync-file")
        real_fsync(fd)

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if str(dst).endswith(".tar.gz"):
            events.append("rename-archive")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)

    key = await storage.create_backup_from_current(community, server)

    server_root = _prune_server_root(tmp_path, community, server)
    archive = server_root / "backups" / f"{key.value}.tar.gz"
    assert archive.is_file()
    assert read_tar(archive.read_bytes()) == NEW
    assert not list((server_root / "backups").glob(".backup.*.tmp"))

    assert "rename-archive" in events
    rename_at = events.index("rename-archive")
    # The tmp-tar (file) fsync makes the archive's data blocks durable BEFORE the
    # rename publishes the listable name; the directory fsync makes that rename durable
    # AFTER it.
    assert "fsync-file" in events and events.index("fsync-file") < rename_at
    assert "fsync-dir" in events and events.index("fsync-dir") > rename_at


async def test_put_backup_fsyncs_dir_after_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # put_backup must fsync backups/ after renaming the archive into place: a power
    # cut after the rename but before the directory flush could lose the rename
    # (the listable backup entry disappears after recovery). Assert the ordering:
    # the archive data (file) fsync precedes the rename, and the directory fsync
    # follows it.
    import os
    import stat as stat_module

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)

    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        is_dir = stat_module.S_ISDIR(os.fstat(fd).st_mode)
        events.append("fsync-dir" if is_dir else "fsync-file")
        real_fsync(fd)

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if str(dst).endswith(".tar.gz"):
            events.append("rename-archive")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)

    # Produce a minimal backup archive to upload.
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"payload"
        info = tarfile.TarInfo(name="world/level.dat")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    archive_bytes = buf.getvalue()

    async def _stream() -> AsyncIterator[bytes]:
        yield archive_bytes

    key = await storage.put_backup(community, server, _stream())

    server_root = _prune_server_root(tmp_path, community, server)
    archive = server_root / "backups" / f"{key.value}.tar.gz"
    assert archive.is_file()

    assert "rename-archive" in events
    rename_at = events.index("rename-archive")
    # The archive data (file) fsync precedes the rename; the backups/ dir fsync
    # follows it — both required for a durable, listable backup.
    assert "fsync-file" in events and events.index("fsync-file") < rename_at
    assert "fsync-dir" in events and events.index("fsync-dir") > rename_at


async def test_sweep_removes_stale_backup_tmp(tmp_path: Path) -> None:
    # A crash mid-pack (create_backup_from_current) or mid-upload (put_backup)
    # leaves a ``.backup.*.tmp`` in backups/. sweep() removes it once it is older
    # than the age threshold.
    import os
    import time

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)

    # Simulate a leaked spool left by a crash mid-pack, aged past the threshold.
    server_root = _prune_server_root(tmp_path, community, server)
    backups_dir = server_root / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stale_tmp = backups_dir / ".backup.deadbeef.tmp"
    stale_tmp.write_bytes(b"partial")
    old = time.time() - 7200
    os.utime(stale_tmp, (old, old))
    assert stale_tmp.exists()

    storage.sweep()

    assert not stale_tmp.exists()
    # No real backup was removed.
    assert not list(backups_dir.glob("*.tar.gz"))


async def test_sweep_spares_young_backup_tmp(tmp_path: Path) -> None:
    # A ``.backup.*.tmp`` younger than the age threshold may belong to a live write
    # still filling it, so the sweep, which also runs on an interval, must leave it
    # alone.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream(NEW))
    await storage.commit_snapshot(handle)

    server_root = _prune_server_root(tmp_path, community, server)
    backups_dir = server_root / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    young_tmp = backups_dir / ".backup.cafef00d.tmp"
    young_tmp.write_bytes(b"in-flight")  # just created -> mtime is now

    storage.sweep()

    assert young_tmp.exists(), "a young spool a live write may be filling must survive"


async def test_commit_snapshot_fsyncs_staged_data_before_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Durability ordering: _publish_and_bump must fsync the staged
    # tree, each file and directory, BEFORE the symlink flip. Otherwise a power cut
    # after commit but before writeback leaves torn .mca files under the new current
    # with the prior snapshot already reclaimed. The generation marker is written
    # before the flip and fsyncs a file and a directory of its own, so the check
    # names the staged paths.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"level.dat": b"data"}))
    log = _DiskLog(monkeypatch, _prune_server_root(tmp_path, community, server))

    await storage.commit_snapshot(handle)

    flip = log.index("rename", "current")
    assert log.staged_fsyncs(before=flip) == {".", "level.dat"}, log.events


async def test_commit_snapshot_fails_when_a_staged_directory_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A staged directory the pre-flip fsync walk cannot list: its
    # entries are never fsynced, so the commit must fail as a failed fsync does,
    # not publish a tree that may be torn after a power loss. The fault is
    # injected only while ``_fsync_tree`` runs, so the integrity walk before it
    # lists the directory normally.
    import errno
    import os

    from mc_server_dashboard_api.storage.adapters import fs as fs_mod
    from mc_server_dashboard_api.storage.domain.errors import StorageUnavailableError

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, OLD)
    base = await storage.current_generation(community, server)
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"region/r.txt": b"NEW"}))

    unlistable: list[str] = []
    injected: list[str] = []
    real_scandir = os.scandir
    real_fsync_tree = fs_mod._fsync_tree

    def scandir_failing(path: str) -> object:
        if unlistable and path == unlistable[0]:
            injected.append(path)
            raise OSError(errno.EIO, "Input/output error", path)
        return real_scandir(path)

    def fsync_tree_with_fault(root: Path) -> None:
        unlistable.append(os.path.join(root, "region"))
        try:
            real_fsync_tree(root)
        finally:
            unlistable.clear()

    monkeypatch.setattr(os, "scandir", scandir_failing)
    monkeypatch.setattr(fs_mod, "_fsync_tree", fsync_tree_with_fault)

    with pytest.raises(StorageUnavailableError):
        await storage.commit_snapshot(handle)

    assert injected, "the walk never listed the staged region directory"
    assert await storage.current_generation(community, server) == base
    await _assert_current_resolves_complete(tmp_path, community, server, [OLD])


# 14 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(14 * 10 + 30)
async def test_restore_backup_fsyncs_staged_data_before_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same ordering as test_commit_snapshot_fsyncs_staged_data_before_flip but
    # through the restore_backup path.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    # Seed a snapshot so restore has a current to flip away from.
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"f": b"old"}))
    await storage.commit_snapshot(handle)

    # Create a backup to restore from.
    key = await storage.create_backup_from_current(community, server)
    log = _DiskLog(monkeypatch, _prune_server_root(tmp_path, community, server))

    await storage.restore_backup(community, server, key)

    flip = log.index("rename", "current")
    assert log.staged_fsyncs(before=flip) == {".", "f"}, log.events


async def test_publish_fsyncs_snapshots_dir_after_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Durability ordering: _publish must fsync the snapshots/ directory
    # after moving the staging dir into it, so the rename entry is durable before
    # the symlink flip. The generation marker is written between the move and the
    # flip and fsyncs the server root, so the check names snapshots/.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    handle = await storage.begin_snapshot(community, server)
    await storage.write_snapshot(handle, tar_stream({"level.dat": b"data"}))
    log = _DiskLog(monkeypatch, _prune_server_root(tmp_path, community, server))

    await storage.commit_snapshot(handle)

    log.in_order(
        ("rename", "snapshots/*"), ("fsync", "snapshots"), ("rename", "current")
    )


# 13 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(13 * 10 + 30)
@pytest.mark.parametrize(
    ("edit", "change", "written", "dirs"),
    [
        pytest.param(
            lambda st, c, s: st.write_file(c, s, RelPath("d/x"), b"new"),
            ("rename", "d/x"),
            {"versions/*.tmp": b"old data", "incoming/write-*": b"new"},
            ["d"],
            id="write_file",
        ),
        pytest.param(
            lambda st, c, s: st.delete_file(c, s, RelPath("d/x")),
            ("unlink", "d/x"),
            {"versions/*.tmp": b"old data"},
            ["d"],
            id="delete_file",
        ),
        pytest.param(
            lambda st, c, s: st.delete_dir(c, s, RelPath("d")),
            ("rmtree", "d"),
            {},
            ["."],
            id="delete_dir",
        ),
        pytest.param(
            lambda st, c, s: st.rename_file(c, s, RelPath("d/x"), RelPath("e/x")),
            ("rename", "e/x"),
            {},
            ["d", "e"],
            id="rename_file",
        ),
        pytest.param(
            lambda st, c, s: st.rename_dir(c, s, RelPath("d"), RelPath("e/d")),
            ("rename", "e/d"),
            {},
            [".", "e"],
            id="rename_dir",
        ),
    ],
)
async def test_an_edit_fsyncs_its_marker_before_the_change_and_its_dirs_after(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: Callable[[FsStorage, CommunityId, ServerId], Awaitable[None]],
    change: tuple[str, str],
    written: dict[str, bytes],
    dirs: list[str],
) -> None:
    """An edit in place makes its generation marker durable before it changes the
    working set, and the directories it changed durable after.

    Without the marker first, a power loss can leave the edit live at the old
    generation, and a Worker holding that generation skips the hydrate.
    ``written`` names the files the edit writes, each fsynced with all its bytes
    before the change. ``change`` and ``dirs`` name paths in the live snapshot.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/x": b"old data"})
    root = _prune_server_root(tmp_path, community, server)
    live = PurePosixPath(os.readlink(root / "current"))
    log = _DiskLog(monkeypatch, root)

    await edit(storage, community, server)

    kind, path = change
    marker, _renamed, _synced, changed = log.in_order(
        ("fsync", ".generation.*.tmp"),
        ("rename", "generation"),
        ("fsync", "."),
        (kind, str(live / path)),
    )
    assert log.size(marker) == (root / "generation").stat().st_size, log.events
    for pattern, data in written.items():
        at = log.index("fsync", pattern)
        assert at < changed and log.size(at) == len(data), log.events
    for directory in dirs:
        log.index("fsync", str(live / directory), after=changed)


class _CopyStoreAt(FailureSeam):
    """Copy the store's root, links kept, the first time ``phase`` is reached.

    The copy is the disk a process killed at that point leaves. :class:`CrashAt`
    cannot stand in for the kill: its exception runs the write's cleanup.
    """

    def __init__(self, phase: PublishPhase, root: Path, copy: Path) -> None:
        self._phase = phase
        self._root = root
        self._copy = copy

    def reach(self, phase: PublishPhase) -> None:
        if phase is self._phase and not self._copy.exists():
            shutil.copytree(self._root, self._copy, symlinks=True)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(11 * 10 + 30)
async def test_a_write_killed_before_its_rename_leaves_the_working_set_as_it_was(
    tmp_path: Path,
) -> None:
    """A process killed between a write's staging and its rename leaves the
    target's directory as it was, and the sweep reclaims what it left."""

    root = tmp_path / "store"
    killed = tmp_path / "killed"
    community, server = new_scope()
    storage = FsStorage(
        root,
        failure_seam=_CopyStoreAt(PublishPhase.AFTER_FILE_TEMP_WRITE, root, killed),
    )
    await publish(storage, community, server, {"world/keep.txt": b"keep"})
    await storage.write_file(community, server, RelPath("world/big.bin"), b"big")

    restarted = FsStorage(killed)
    entries = await restarted.list_dir(community, server, RelPath("world"))
    assert [entry.name for entry in entries] == ["keep.txt"]
    incoming = snapshot_dir(killed, community, server).parent.parent / "incoming"
    assert len(list(incoming.iterdir())) == 1
    restarted.sweep()
    assert list(incoming.iterdir()) == []


async def test_crash_mid_version_capture_leaves_no_visible_version(
    tmp_path: Path,
) -> None:
    """A crash after the version temp is fsynced but before the rename leaves no
    visible version entry. The in-process exception path cleans the temp (the
    except-BaseException clause), but in a real SIGKILL it would survive as
    dot-prefixed litter — tested by the sweep tests below.
    """

    community, server = new_scope()
    storage = FsStorage(tmp_path)
    await publish(storage, community, server, {"cfg": b"v0"})

    crashed = FsStorage(
        tmp_path,
        failure_seam=CrashAt(PublishPhase.AFTER_VERSION_TEMP_WRITE),
    )
    with pytest.raises(InjectedCrash):
        await crashed.write_file(community, server, RelPath("cfg"), b"v1")

    # current/ must still hold the OLD content (the atomic overwrite never renamed).
    recovered = FsStorage(tmp_path)
    content = await recovered.read_file(community, server, RelPath("cfg"))
    assert content == b"v0"

    # No visible version listed — the temp never renamed into place.
    versions = await recovered.list_file_versions(community, server, RelPath("cfg"))
    assert versions == []


async def test_sweep_reclaims_stale_version_capture_litter(tmp_path: Path) -> None:
    """Sweep removes version-capture temp siblings older than the age threshold."""

    import os
    import time

    community, server = new_scope()
    storage = FsStorage(tmp_path)
    await publish(storage, community, server, {"cfg": b"v0"})

    # Plant a stale version litter file.
    server_root = (
        tmp_path / "communities" / str(community.value) / "servers" / str(server.value)
    )
    versions_dir = server_root / "versions" / "cfg"
    versions_dir.mkdir(parents=True, exist_ok=True)
    stale = versions_dir / ".some-id.deadbeef.tmp"
    stale.write_bytes(b"partial")
    old = time.time() - 7200
    os.utime(stale, (old, old))

    storage.sweep()

    assert not stale.exists()


async def test_sweep_spares_young_version_capture_litter(tmp_path: Path) -> None:
    """Sweep leaves version-capture temp siblings younger than the age threshold."""

    community, server = new_scope()
    storage = FsStorage(tmp_path)
    await publish(storage, community, server, {"cfg": b"v0"})

    server_root = (
        tmp_path / "communities" / str(community.value) / "servers" / str(server.value)
    )
    versions_dir = server_root / "versions" / "cfg"
    versions_dir.mkdir(parents=True, exist_ok=True)
    young = versions_dir / ".some-id.cafef00d.tmp"
    young.write_bytes(b"in-flight")

    storage.sweep()

    assert young.exists(), (
        "young version litter a live capture may be filling must survive"
    )


async def test_sweep_skips_dot_tmp_shaped_version_directory(
    tmp_path: Path,
) -> None:
    """A rel_path like ``.env.tmp`` creates a ``versions/.env.tmp/`` directory.

    The rglob ``.*.tmp`` matches it, but sweep must not attempt to unlink a
    directory — that would raise IsADirectoryError and crash startup.
    """

    import os
    import time

    community, server = new_scope()
    storage = FsStorage(tmp_path)
    await publish(storage, community, server, {".env.tmp": b"SECRET=x"})

    # Plant the versions directory for that rel_path (mimics a prior capture).
    server_root = (
        tmp_path / "communities" / str(community.value) / "servers" / str(server.value)
    )
    dot_tmp_dir = server_root / "versions" / ".env.tmp"
    dot_tmp_dir.mkdir(parents=True, exist_ok=True)
    # Place a real version file inside it.
    version_file = dot_tmp_dir / "00000000000000001-abcdefab"
    version_file.write_bytes(b"SECRET=old")
    # Age the directory past the sweep threshold so it would be a candidate.
    old = time.time() - 7200
    os.utime(dot_tmp_dir, (old, old))

    # Must not raise IsADirectoryError.
    storage.sweep()

    # The directory and its contents survive.
    assert dot_tmp_dir.is_dir()
    assert version_file.exists()


# 12 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
async def test_version_capture_fsyncs_before_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_atomic_copy fsyncs the temp data before renaming it into versions/ and
    fsyncs the versions directory after the rename.
    """

    import os
    import stat as stat_module

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"cfg": b"v0"})

    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        is_dir = stat_module.S_ISDIR(os.fstat(fd).st_mode)
        events.append("fsync-dir" if is_dir else "fsync-file")
        real_fsync(fd)

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        dst_str = str(dst)
        # The version rename target is inside a versions/ directory and is NOT a
        # .tmp file (the temp is the source).
        if "/versions/" in dst_str and not dst_str.endswith(".tmp"):
            events.append("rename-version")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)

    await storage.write_file(community, server, RelPath("cfg"), b"v1")

    assert "rename-version" in events
    rename_at = events.index("rename-version")
    # The temp-file fsync precedes the rename (data is durable).
    assert "fsync-file" in events and events.index("fsync-file") < rename_at
    # The directory fsync follows the rename (rename entry is durable).
    dir_fsyncs_after = [
        i for i, e in enumerate(events) if e == "fsync-dir" and i > rename_at
    ]
    assert dir_fsyncs_after, "no dir fsync after version rename — entry not durable"


# 24 fsyncs on the fs backend. Under heavy IO load a 12-fsync test hit the
# suite-wide 120 s cap, so the budget is 10 s per fsync plus 30 s.
@pytest.mark.timeout(24 * 10 + 30)
async def test_version_litter_does_not_consume_retention_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dot-prefixed leftover must not count toward the retention limit and must
    not cause legitimate versions to be pruned away.
    """

    import mc_server_dashboard_api.storage.adapters.fs as fs_module

    storage = FsStorage(tmp_path, version_retention=2)
    community, server = new_scope()
    await publish(storage, community, server, {"cfg": b"v0"})

    # Use crafted ids to control ordering.
    crafted = iter([f"{n:020d}-aaaaaaaa" for n in range(1, 100)])
    monkeypatch.setattr(fs_module, "_new_version_id", lambda: next(crafted))

    # Write v1 (captures v0), then v2 (captures v1) — retention=2 keeps both.
    await storage.write_file(community, server, RelPath("cfg"), b"v1")
    await storage.write_file(community, server, RelPath("cfg"), b"v2")

    # Plant litter in the versions directory.
    server_root = (
        tmp_path / "communities" / str(community.value) / "servers" / str(server.value)
    )
    versions_dir = server_root / "versions" / "cfg"
    litter = versions_dir / ".fake-id.tmp"
    litter.write_bytes(b"leftover")

    # Write v3 (captures v2) — retention=2 means oldest of [v0, v1, v2] pruned.
    await storage.write_file(community, server, RelPath("cfg"), b"v3")

    # Still exactly 2 visible versions (the litter is not counted).
    versions = await storage.list_file_versions(community, server, RelPath("cfg"))
    assert len(versions) == 2
    # Litter still on disk (not removed by prune, only by sweep).
    assert litter.exists()
