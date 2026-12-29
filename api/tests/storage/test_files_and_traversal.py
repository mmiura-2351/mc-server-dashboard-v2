"""fs-specific file ops: symlink traversal containment + version-id ordering.

The backend-agnostic file read/edit/version/rollback contract is in
``test_port_contract.py`` (run against both adapters). This file keeps only the
fs realization details that reach into the filesystem: symlink-escape rejection
(object storage has no symlinks, Section 6/7.3), the fs version-id ordering /
oldest-pruning, and the delete-racing-a-read window of the fs read paths —
streaming and whole-bytes alike — all of which depend on the fs module internals.
"""

from __future__ import annotations

import asyncio
import builtins
import errno
import io
import os
import shutil
import tarfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mc_server_dashboard_api.storage.adapters import fs as fs_module
from mc_server_dashboard_api.storage.adapters.fs import (
    _DEFAULT_MAX_RESTORE_BYTES,
    FsStorage,
    _extract_tar_gz_into,
    _new_version_id,
)
from mc_server_dashboard_api.storage.domain.errors import (
    NameTooLongError,
    NotFoundError,
    PathTraversalError,
    StorageUnavailableError,
    SymlinkRefusedError,
)
from mc_server_dashboard_api.storage.domain.port import SubtreeExtent
from mc_server_dashboard_api.storage.domain.value_objects import RelPath
from tests.storage.helpers import (
    drain,
    new_scope,
    publish,
    snapshot_dir,
    stream_of,
)


async def test_read_rejects_symlink_escape(tmp_path: Path) -> None:
    """A symlink inside current/ pointing outside the root is refused (Section 6)."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"x"})

    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"top-secret")
    live = snapshot_dir(tmp_path, community, server)
    os.symlink(secret, live / "escape")

    with pytest.raises(PathTraversalError):
        await storage.read_file(community, server, RelPath("escape"))


async def test_list_dir_rejects_symlink_escape(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"x"})

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    live = snapshot_dir(tmp_path, community, server)
    os.symlink(outside_dir, live / "escape_dir")

    with pytest.raises(PathTraversalError):
        await storage.list_dir(community, server, RelPath("escape_dir"))


async def test_internal_symlink_within_root_is_refused_not_followed(
    tmp_path: Path,
) -> None:
    """Staying inside current/ is not a licence to follow the link.

    Containment answers only "does this path leave the root", never "may this path
    be followed": a symlink is refused at EVERY component, so contained means
    ``symlink_refused`` rather than allowed. Escaping still outranks it (the test
    above), which is what keeps the two verdicts in the order Section 6 fixes.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/data": b"inside"})

    live = snapshot_dir(tmp_path, community, server)
    os.symlink(live / "real", live / "alias")
    with pytest.raises(SymlinkRefusedError):
        await storage.read_file(community, server, RelPath("alias/data"))


async def test_make_dir_materializes_empty_dir_and_survives_hydrate(
    tmp_path: Path,
) -> None:
    """fs materializes a real empty directory that survives a hydrate round-trip.

    The hydrate tar emits directory members, so an empty directory created via
    ``make_dir`` is preserved in the streamed working set.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"server.properties": b"x"})

    await storage.make_dir(community, server, RelPath("plugins"))

    live = snapshot_dir(tmp_path, community, server)
    assert (live / "plugins").is_dir()
    # The empty dir lists as empty rather than 404-ing.
    assert await storage.list_dir(community, server, RelPath("plugins")) == []


# A delete racing an in-flight read. ``delete_file`` unlinks IN PLACE inside the
# live snapshot, and the active-reader lease protects the snapshot DIRECTORY, not
# the files in it, so a DELETE /files can land between a download's start and its
# open. The window is microseconds wide, so it is staged rather than raced: the
# file is really deleted and ``Path.is_file`` is then pinned to the pre-delete
# answer, which is what an existence pre-check would observe. The stream must
# report the Port's own NotFoundError; a bare ``FileNotFoundError`` is not
# translated by the servers seam and reaches the edge as a 500. Pinning
# ``is_file`` also makes these tests fail if a check-then-open pre-check is added.


def _stale_existence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``Path.is_file`` report the pre-delete answer for every path."""

    monkeypatch.setattr(Path, "is_file", lambda self, *args, **kwargs: True)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(11 * 10 + 30)
async def test_open_file_stream_delete_racing_the_open_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})

    stream = storage.open_file_stream(community, server, RelPath("f"))
    await storage.delete_file(community, server, RelPath("f"))
    _stale_existence(monkeypatch)

    with pytest.raises(NotFoundError):
        await drain(stream)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(11 * 10 + 30)
async def test_view_file_stream_delete_racing_the_open_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pinned working-set view has the same window: the pin holds the dir."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})

    async with storage.open_working_set_view(community, server) as view:
        stream = view.open_file_stream(RelPath("f"))
        await storage.delete_file(community, server, RelPath("f"))
        # The lease did not hold the file back: it is gone from the pinned tree.
        assert not (snapshot_dir(tmp_path, community, server) / "f").exists()
        _stale_existence(monkeypatch)

        with pytest.raises(NotFoundError):
            await drain(stream)


# A path that names no readable file. These open failures are the plain miss:
# the path is gone (ENOENT), it names a directory (EISDIR), it is reached through
# a non-directory (ENOTDIR), or it is a symlink that loops (ELOOP); an over-long
# component (ENAMETOOLONG) is one too, below. ELOOP has no
# dedicated ``OSError`` subclass, so the open translates by errno rather than by
# exception type; the servers-side seam translates :class:`NotFoundError` only, so
# an untranslated ELOOP would be a 500 on a path ``read_file`` answers as a miss.
#
# The filter must stay a filter: EACCES and EIO name a path that DOES exist and
# must escape as themselves rather than be reported as a missing file.


def _plant_symlink_loop(path: Path) -> None:
    """Replace ``path`` with a symlink to itself; opening it fails with ELOOP."""

    path.unlink(missing_ok=True)
    path.symlink_to(path.name)


def _open_fails(monkeypatch: pytest.MonkeyPatch, target: Path, err: int) -> None:
    """Make opening ``target`` fail with ``err``, leaving every other open alone.

    EIO cannot be staged on a real file at all and EACCES does not bind a root
    test runner, so the errnos that must NOT be swallowed are injected at the one
    call the helpers make.
    """

    real_open = builtins.open

    def _fake_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(file) == target:
            raise OSError(err, os.strerror(err), str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(fs_module, "open", _fake_open, raising=False)


def _raised_errno(exc: BaseException) -> int | None:
    """The errno of a failure an operation propagated rather than called a miss.

    A transient fault such as EIO propagates as ``StorageUnavailableError`` over
    the ``OSError``, and a standing one such as EACCES as itself.
    """

    fault = exc.__cause__ if isinstance(exc, StorageUnavailableError) else exc
    assert isinstance(fault, OSError)
    return fault.errno


async def test_read_file_on_a_symlink_loop_is_not_found(tmp_path: Path) -> None:
    """The read path's answer, which the stream paths have to agree with."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    _plant_symlink_loop(snapshot_dir(tmp_path, community, server) / "loop")

    with pytest.raises(NotFoundError):
        await storage.read_file(community, server, RelPath("loop"))


async def test_open_file_stream_on_a_symlink_loop_is_not_found(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    _plant_symlink_loop(snapshot_dir(tmp_path, community, server) / "loop")

    with pytest.raises(NotFoundError):
        await drain(storage.open_file_stream(community, server, RelPath("loop")))


async def test_view_file_stream_on_a_symlink_loop_is_not_found(tmp_path: Path) -> None:
    """The pinned working-set view opens the same way, so it folds the same set."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    _plant_symlink_loop(snapshot_dir(tmp_path, community, server) / "loop")

    async with storage.open_working_set_view(community, server) as view:
        with pytest.raises(NotFoundError):
            await drain(view.open_file_stream(RelPath("loop")))


async def test_open_jar_on_a_symlink_loop_is_not_found(tmp_path: Path) -> None:
    """The JAR/backup egress helper is the same shape and folds the same set."""

    storage = FsStorage(tmp_path)
    key = await storage.put_jar(stream_of(b"jar-bytes"))
    _plant_symlink_loop(storage._jar_path(key))

    with pytest.raises(NotFoundError):
        await drain(storage.open_jar(key))


@pytest.mark.parametrize("err", [errno.EACCES, errno.EIO])
async def test_open_file_stream_propagates_a_non_miss_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    _open_fails(monkeypatch, snapshot_dir(tmp_path, community, server) / "f", err)

    with pytest.raises((OSError, StorageUnavailableError)) as caught:
        await drain(storage.open_file_stream(community, server, RelPath("f")))
    assert _raised_errno(caught.value) == err


@pytest.mark.parametrize("err", [errno.EACCES, errno.EIO])
async def test_view_file_stream_propagates_a_non_miss_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})

    async with storage.open_working_set_view(community, server) as view:
        _open_fails(monkeypatch, snapshot_dir(tmp_path, community, server) / "f", err)

        with pytest.raises((OSError, StorageUnavailableError)) as caught:
            await drain(view.open_file_stream(RelPath("f")))
        assert _raised_errno(caught.value) == err


@pytest.mark.parametrize("err", [errno.EACCES, errno.EIO])
async def test_open_jar_propagates_a_non_miss_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    storage = FsStorage(tmp_path)
    key = await storage.put_jar(stream_of(b"jar-bytes"))
    _open_fails(monkeypatch, storage._jar_path(key), err)

    with pytest.raises((OSError, StorageUnavailableError)) as caught:
        await drain(storage.open_jar(key))
    assert _raised_errno(caught.value) == err


# A delete racing a NON-streaming read: ``read_file``, ``backup_size`` and
# ``list_dir``. The reader lease does not close that window -- ``delete_file`` /
# ``delete_dir`` remove in place, inside the very tree the lease pins -- and a bare
# ``FileNotFoundError`` there would reach the servers seam untranslated (it
# translates :class:`NotFoundError` only), a 500 on ``GET .../files?path=``.
# Staged the same way as the stream races above: the entry is really removed and
# the existence predicate is then pinned to the pre-delete answer, which is what
# an existence pre-check would observe.


def _stale_dir_existence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``Path.is_dir`` report the pre-delete answer for every path."""

    monkeypatch.setattr(Path, "is_dir", lambda self, *args, **kwargs: True)


# 11 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(11 * 10 + 30)
async def test_read_file_delete_racing_the_read_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})

    await storage.delete_file(community, server, RelPath("f"))
    _stale_existence(monkeypatch)

    with pytest.raises(NotFoundError):
        await storage.read_file(community, server, RelPath("f"))


async def test_backup_size_delete_racing_the_stat_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    key = await storage.create_backup_from_current(community, server)

    await storage.delete_backup(community, server, key)
    _stale_existence(monkeypatch)

    with pytest.raises(NotFoundError):
        await storage.backup_size(community, server, key)


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
async def test_list_dir_delete_racing_the_iterdir_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/f": b"DATA"})

    await storage.delete_dir(community, server, RelPath("d"))
    _stale_dir_existence(monkeypatch)

    with pytest.raises(NotFoundError):
        await storage.list_dir(community, server, RelPath("d"))


# 10 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(10 * 10 + 30)
async def test_view_list_dir_delete_racing_the_iterdir_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pinned working-set view has the same window: the pin holds the tree."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/f": b"DATA"})

    async with storage.open_working_set_view(community, server) as view:
        await storage.delete_dir(community, server, RelPath("d"))
        _stale_dir_existence(monkeypatch)

        with pytest.raises(NotFoundError):
            await view.list_dir(RelPath("d"))


async def test_list_dir_on_a_file_path_stays_a_miss(tmp_path: Path) -> None:
    """Listing a FILE is the Port's miss, ``directory not found``.

    ``iterdir`` on a deleted directory (ENOENT) and ``iterdir`` on a path that is a
    file (ENOTDIR) are different errnos, and both are the one miss the Port
    models. The object backend answers a file path the same way (an empty prefix
    listing under a non-empty sub-key), so the fold is the contract rather than an
    fs accident — pinned across both backends in ``test_port_contract.py``.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})

    with pytest.raises(NotFoundError):
        await storage.list_dir(community, server, RelPath("f"))


# An over-long path component. ``RelPath`` bounds neither component nor total
# length, and ``is_file`` / ``is_dir`` RAISE ENAMETOOLONG rather than answer False.
# A component longer than the filesystem allows cannot name an existing file, so
# the answer is the Port's miss: the errno is in the shared
# ``_NOT_A_READABLE_FILE`` set, which keeps the read, stream and listing paths
# agreeing on it.

_TOO_LONG = "x" * 300  # past NAME_MAX (255) on every mainstream filesystem


async def test_over_long_name_is_a_miss_on_every_read_path(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    rel = RelPath(_TOO_LONG)

    with pytest.raises(NotFoundError):
        await storage.read_file(community, server, rel)
    with pytest.raises(NotFoundError):
        await drain(storage.open_file_stream(community, server, rel))
    with pytest.raises(NotFoundError):
        await storage.list_dir(community, server, rel)
    async with storage.open_working_set_view(community, server) as view:
        with pytest.raises(NotFoundError):
            await drain(view.open_file_stream(rel))
        with pytest.raises(NotFoundError):
            await view.list_dir(rel)


# A delete racing ONE LISTED CHILD. ``Path.iterdir`` drains an ``os.scandir``
# into a list before it yields anything, so the listing works from an atomic
# snapshot of the directory and then describes each name in it. A name unlinked
# in between is omitted, matching the object backend, whose listing is one
# ``list_objects`` response a concurrently deleted key simply is not in.
#
# Staged as the real race rather than a stubbed predicate: the entry is really
# unlinked as the snapshot is taken, which IS the window between the snapshot and
# the stat that follows it.


def _unlink_after_the_snapshot(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Really delete ``name`` in the window between the snapshot and the stats."""

    real_iterdir = Path.iterdir

    def snapshot_then_unlink(self: Path) -> Iterator[Path]:
        children = list(real_iterdir(self))
        for child in children:
            if child.name == name:
                child.unlink()
        return iter(children)

    monkeypatch.setattr(Path, "iterdir", snapshot_then_unlink)


def _rmtree_after_the_snapshot(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Really delete the listed DIRECTORY itself, once its snapshot is taken."""

    real_iterdir = Path.iterdir

    def snapshot_then_rmtree(self: Path) -> Iterator[Path]:
        children = list(real_iterdir(self))
        if self.name == name:
            shutil.rmtree(self)
        return iter(children)

    monkeypatch.setattr(Path, "iterdir", snapshot_then_rmtree)


def _child_stat_fails(monkeypatch: pytest.MonkeyPatch, name: str, err: int) -> None:
    """Fail the ``stat`` of one listed child with ``err``, leaving the rest real.

    Patching ``Path.stat`` still intercepts the listing's ``Path.lstat``
    because pathlib implements ``lstat`` as ``stat(follow_symlinks=False)``.
    If that delegation ever changes, these tests fail loudly (the injected errno
    never arrives) rather than silently passing, so the coupling is safe to rely on.
    """

    real_stat = Path.stat

    def _fake_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == name:
            raise OSError(err, os.strerror(err), str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _fake_stat)


async def test_list_dir_omits_a_child_deleted_after_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA", "d/gone": b"DATA"})
    _unlink_after_the_snapshot(monkeypatch, "gone")

    entries = await storage.list_dir(community, server, RelPath("d"))

    assert [entry.name for entry in entries] == ["keep"]


async def test_view_list_dir_omits_a_child_deleted_after_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pinned working-set view describes its children the same way."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA", "d/gone": b"DATA"})

    async with storage.open_working_set_view(community, server) as view:
        _unlink_after_the_snapshot(monkeypatch, "gone")

        entries = await view.list_dir(RelPath("d"))

    assert [entry.name for entry in entries] == ["keep"]


@pytest.mark.parametrize("err", [errno.EACCES, errno.EIO, errno.ENOTDIR])
async def test_list_dir_propagates_a_non_vanish_child_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    """Only the child's OWN disappearance is omitted.

    EACCES and EIO name a child that does exist, and ENOTDIR means the PARENT
    stopped being a directory under the listing — reporting any of them as "that
    entry is gone" would hide a real failure behind a short listing.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA", "d/bad": b"DATA"})
    _child_stat_fails(monkeypatch, "bad", err)

    with pytest.raises((OSError, StorageUnavailableError)) as caught:
        await storage.list_dir(community, server, RelPath("d"))
    assert _raised_errno(caught.value) == err


@pytest.mark.parametrize("err", [errno.EACCES, errno.EIO, errno.ENOTDIR])
async def test_view_list_dir_propagates_a_non_vanish_child_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA", "d/bad": b"DATA"})

    async with storage.open_working_set_view(community, server) as view:
        _child_stat_fails(monkeypatch, "bad", err)

        with pytest.raises((OSError, StorageUnavailableError)) as caught:
            await view.list_dir(RelPath("d"))
        assert _raised_errno(caught.value) == err


async def test_list_dir_of_a_directory_deleted_after_the_snapshot_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Omitting the vanished entries must not report a deleted directory as empty.

    Every child of a ``delete_dir``'d directory vanishes at once, so omitting them
    all would answer ``[]`` — "this directory exists and is empty" — for a
    directory that is gone, contradicting the miss
    ``test_list_dir_delete_racing_the_iterdir_is_not_found`` pins. The object
    backend answers a prefix with no members the same way: ``directory not found``.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/f": b"DATA"})
    _rmtree_after_the_snapshot(monkeypatch, "d")

    with pytest.raises(NotFoundError):
        await storage.list_dir(community, server, RelPath("d"))


async def test_list_dir_omits_the_last_child_without_reporting_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory outlives its last entry: empty, not the miss above.

    The boundary the guard has to get right — "every entry vanished because the
    DIRECTORY went" is the miss; "the entries went" is an empty listing.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/gone": b"DATA"})
    _unlink_after_the_snapshot(monkeypatch, "gone")

    assert await storage.list_dir(community, server, RelPath("d")) == []


async def test_list_dir_of_an_empty_directory_is_still_empty(tmp_path: Path) -> None:
    """A directory that really is empty lists as empty, not as a miss."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    await storage.make_dir(community, server, RelPath("d"))

    assert await storage.list_dir(community, server, RelPath("d")) == []


# A listed child that is a SYMLINK. A listing describes the link itself
# (``lstat``), never its target, so a dangling link and a link loop, real dirents
# ``ls`` shows, are each described as what it is, a link, with ``is_dir=False``
# and the link's own size (the target string's length). A target-following
# ``stat`` would fail on both (ENOENT, ELOOP).
#
# The Worker's running-server listing also describes the entry without following
# it (``unix.Fstatat(..., AT_SYMLINK_NOFOLLOW)`` in ``instancemanager.go``). A
# link to a DIRECTORY is therefore listed with ``is_dir=False``; that is the
# accepted trade.


async def test_list_dir_describes_a_dangling_symlink_as_the_link(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA"})
    (snapshot_dir(tmp_path, community, server) / "d" / "broken").symlink_to("nowhere")

    entries = await storage.list_dir(community, server, RelPath("d"))

    broken = next(entry for entry in entries if entry.name == "broken")
    assert broken.is_dir is False
    assert broken.size == len("nowhere")


async def test_view_list_dir_describes_a_dangling_symlink_as_the_link(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA"})
    (snapshot_dir(tmp_path, community, server) / "d" / "broken").symlink_to("nowhere")

    async with storage.open_working_set_view(community, server) as view:
        entries = await view.list_dir(RelPath("d"))

    broken = next(entry for entry in entries if entry.name == "broken")
    assert broken.is_dir is False
    assert broken.size == len("nowhere")


async def test_list_dir_describes_a_symlink_loop_as_the_link(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA"})
    _plant_symlink_loop(snapshot_dir(tmp_path, community, server) / "d" / "loop")

    entries = await storage.list_dir(community, server, RelPath("d"))

    loop = next(entry for entry in entries if entry.name == "loop")
    assert loop.is_dir is False
    assert loop.size == len("loop")


async def test_view_list_dir_describes_a_symlink_loop_as_the_link(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA"})
    _plant_symlink_loop(snapshot_dir(tmp_path, community, server) / "d" / "loop")

    async with storage.open_working_set_view(community, server) as view:
        entries = await view.list_dir(RelPath("d"))

    loop = next(entry for entry in entries if entry.name == "loop")
    assert loop.is_dir is False
    assert loop.size == len("loop")


async def test_list_dir_does_not_follow_a_symlink_to_a_directory(
    tmp_path: Path,
) -> None:
    """The link is described, not the directory it points at."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA", "real/inner": b"X"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "d" / "alias").symlink_to("../real")

    entries = await storage.list_dir(community, server, RelPath("d"))

    alias = next(entry for entry in entries if entry.name == "alias")
    assert alias.is_dir is False
    assert alias.size == len("../real")


async def test_view_list_dir_does_not_follow_a_symlink_to_a_directory(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"d/keep": b"DATA", "real/inner": b"X"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "d" / "alias").symlink_to("../real")

    async with storage.open_working_set_view(community, server) as view:
        entries = await view.list_dir(RelPath("d"))

    alias = next(entry for entry in entries if entry.name == "alias")
    assert alias.is_dir is False
    assert alias.size == len("../real")


# LISTING a symlink dirent by its own path. The parent listing calls ``alias`` a
# file, and the download endpoint picks the single-file or the directory-zip
# branch from a ``list_dir`` probe on the entry's own path, so that probe must
# not list the link's TARGET. The listing resolves the way every other read does:
# a symlink component is the modelled ``SymlinkRefusedError`` (422
# ``symlink_refused`` at the edge), and containment still runs first, so an
# escaping link stays a PathTraversalError.


async def test_list_dir_of_a_symlink_to_a_directory_is_refused(
    tmp_path: Path,
) -> None:
    """The link's own path lists nothing, exactly as its parent describes it."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner": b"X"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    entries = await storage.list_dir(community, server, RelPath("."))

    listed = next(entry for entry in entries if entry.name == "alias")
    assert listed.is_dir is False  # the parent's answer
    # and the same answer by the link's own path: the refusal, not a
    # miss -- the entry is right there in the listing above
    with pytest.raises(SymlinkRefusedError):
        await storage.list_dir(community, server, RelPath("alias"))


async def test_view_list_dir_of_a_symlink_to_a_directory_is_refused(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner": b"X"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    async with storage.open_working_set_view(community, server) as view:
        entries = await view.list_dir(RelPath("."))

        listed = next(entry for entry in entries if entry.name == "alias")
        assert listed.is_dir is False
        with pytest.raises(SymlinkRefusedError):
            await view.list_dir(RelPath("alias"))


async def test_listing_through_an_intermediate_symlink_is_refused(
    tmp_path: Path,
) -> None:
    """A directory reached THROUGH a link does not list either.

    The listing refuses a link at any component, as the Worker's running-server
    listing does.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner/data": b"inside"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    with pytest.raises(SymlinkRefusedError):
        await storage.list_dir(community, server, RelPath("alias/inner"))


# The OCCUPIED-NAME question. A rename's never-clobber pre-check asks whether a
# name is taken. It cannot be composed out of the read methods: a symlink dirent
# answers neither a read nor a listing, yet it occupies its name, and a rename
# that believed otherwise would land on whatever the link points at.
#
# ``path_exists`` therefore resolves as a read does, but describes the leaf as
# itself: a link in the parent chain is refused, and containment runs first.


async def test_a_symlink_occupies_its_name_although_nothing_can_read_it(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner": b"X", "big.bin": b"B"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")
    (live / "link.bin").symlink_to("big.bin")
    (live / "broken").symlink_to("nowhere")
    _plant_symlink_loop(live / "loop")

    for name in ("alias", "link.bin", "broken", "loop"):
        assert await storage.path_exists(community, server, RelPath(name)), name


async def test_a_name_under_a_symlink_parent_is_refused_not_probed(
    tmp_path: Path,
) -> None:
    """The probe refuses a link in the parent chain, as every read does.

    Nothing can reach a name below a link, so nothing has to be protected from
    clobbering it: never-clobber rests on the rename's own resolve refusing the
    same path, not on this probe.

    The LEAF stays described as itself (the test above): a link occupies its name.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner": b"X", "real/sub/f": b"Y"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    for name in ("alias/inner", "alias/sub", "alias/free"):
        with pytest.raises(SymlinkRefusedError):
            await storage.path_exists(community, server, RelPath(name))


async def test_path_exists_of_an_escaping_symlink_is_still_a_traversal_refusal(
    tmp_path: Path,
) -> None:
    """Containment outranks the answer here too: an escape is refused, not reported."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"x"})
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"top-secret")
    (snapshot_dir(tmp_path, community, server) / "escape").symlink_to(secret)

    with pytest.raises(PathTraversalError):
        await storage.path_exists(community, server, RelPath("escape"))


# A MUTATION reached through a symlink parent. One resolve rule for every Port
# operation, mutations included: a mutation that followed an intermediate link
# would edit, move or destroy something no read can reach and no listing
# describes, through a name the browser draws under a different parent. So the
# parent chain refuses for a mutation exactly as it does for a read.
#
# What a mutation does with a link as its LEAF is the next tests' question, so
# these plant the link strictly ABOVE the leaf.


async def test_mutations_under_a_symlink_parent_are_refused(tmp_path: Path) -> None:
    """Every mutation refuses the path, and the link's target is left intact."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner": b"X", "g": b"G"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    with pytest.raises(SymlinkRefusedError):
        await storage.write_file(community, server, RelPath("alias/inner"), b"EDITED")
    with pytest.raises(SymlinkRefusedError):
        await storage.delete_file(community, server, RelPath("alias/inner"))
    with pytest.raises(SymlinkRefusedError):
        await storage.make_dir(community, server, RelPath("alias/new"))
    with pytest.raises(SymlinkRefusedError):
        await storage.rename_file(
            community, server, RelPath("alias/inner"), RelPath("moved")
        )
    with pytest.raises(SymlinkRefusedError):
        await storage.rename_file(
            community, server, RelPath("g"), RelPath("alias/inner")
        )

    assert (live / "real" / "inner").read_bytes() == b"X"
    assert not (live / "real" / "new").exists()
    assert (live / "g").read_bytes() == b"G"


# A MUTATION on a symlink LEAF dirent. The listing describes the dirent, so the
# mutation surface must act on the dirent too. A symlink dirent supports exactly
# two operations -- being listed and being deleted; every other mutation refuses.
# delete unlinks the LINK (never the target it points at) and captures no version
# (a link has no Port-readable content to retain); write / rename-source /
# make_dir refuse; delete_dir misses (a link is never a directory dirent); retain
# is a no-op.


async def test_delete_file_unlinks_a_working_link_and_keeps_its_target(
    tmp_path: Path,
) -> None:
    """The dirent goes; the target's bytes stay; no version is captured."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real.txt": b"TARGET"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "link.txt").symlink_to("real.txt")
    before = await storage.current_generation(community, server)

    await storage.delete_file(community, server, RelPath("link.txt"))

    assert not (live / "link.txt").exists(follow_symlinks=False)
    assert (live / "real.txt").read_bytes() == b"TARGET"
    # A link has no content to retain, so nothing lands in the version ring.
    assert (
        await storage.list_file_versions(community, server, RelPath("link.txt")) == []
    )
    # An authoritative edit still bumps the generation.
    assert await storage.current_generation(community, server) == before + 1


async def test_delete_file_unlinks_a_dangling_link(tmp_path: Path) -> None:
    """A visible broken link is removable rather than a 404."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"keep": b"K"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "broken").symlink_to("nowhere")

    await storage.delete_file(community, server, RelPath("broken"))

    assert not (live / "broken").exists(follow_symlinks=False)


async def test_delete_file_unlinks_a_looping_link(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"keep": b"K"})
    live = snapshot_dir(tmp_path, community, server)
    _plant_symlink_loop(live / "loop")

    await storage.delete_file(community, server, RelPath("loop"))

    assert not (live / "loop").exists(follow_symlinks=False)


async def test_delete_dir_on_a_link_to_a_directory_is_a_miss(tmp_path: Path) -> None:
    """A link is never a directory dirent, so delete_dir leaves the subtree."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner": b"X"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    with pytest.raises(NotFoundError):
        await storage.delete_dir(community, server, RelPath("alias"))

    assert (live / "real" / "inner").read_bytes() == b"X"
    assert (live / "alias").is_symlink()


async def test_write_file_on_a_link_is_refused_and_leaves_the_target(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real.txt": b"TARGET"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "link.txt").symlink_to("real.txt")

    with pytest.raises(SymlinkRefusedError):
        await storage.write_file(community, server, RelPath("link.txt"), b"EDITED")

    assert (live / "real.txt").read_bytes() == b"TARGET"
    assert (live / "link.txt").is_symlink()


async def test_write_file_on_a_dangling_link_is_refused_not_materialized(
    tmp_path: Path,
) -> None:
    """A write must not follow the link and create the target it dangles at."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"keep": b"K"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "broken").symlink_to("nowhere")

    with pytest.raises(SymlinkRefusedError):
        await storage.write_file(community, server, RelPath("broken"), b"EDITED")

    assert not (live / "nowhere").exists()


async def test_rename_file_with_a_link_source_is_refused(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real.txt": b"TARGET"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "link.txt").symlink_to("real.txt")

    with pytest.raises(SymlinkRefusedError):
        await storage.rename_file(
            community, server, RelPath("link.txt"), RelPath("moved.txt")
        )

    assert (live / "real.txt").read_bytes() == b"TARGET"
    assert (live / "link.txt").is_symlink()
    assert not (live / "moved.txt").exists(follow_symlinks=False)


async def test_rename_dir_with_a_link_source_is_refused(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/inner": b"X"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    with pytest.raises(SymlinkRefusedError):
        await storage.rename_dir(community, server, RelPath("alias"), RelPath("moved"))

    assert (live / "real" / "inner").read_bytes() == b"X"
    assert (live / "alias").is_symlink()
    assert not (live / "moved").exists(follow_symlinks=False)


async def test_make_dir_onto_a_link_is_refused(tmp_path: Path) -> None:
    """make_dir onto a dangling link must not follow it and materialize a dir."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"keep": b"K"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "broken").symlink_to("nowhere")

    with pytest.raises(SymlinkRefusedError):
        await storage.make_dir(community, server, RelPath("broken"))

    assert (live / "broken").is_symlink()
    assert not (live / "nowhere").exists()


async def test_retain_file_version_on_a_link_is_a_no_op(tmp_path: Path) -> None:
    """A link has no content to retain, so the version ring stays empty."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real.txt": b"TARGET"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "link.txt").symlink_to("real.txt")

    await storage.retain_file_version(community, server, RelPath("link.txt"))

    assert (
        await storage.list_file_versions(community, server, RelPath("link.txt")) == []
    )


async def test_a_leaf_link_occupies_its_name_so_a_rename_dest_never_clobbers(
    tmp_path: Path,
) -> None:
    """The never-clobber probe reports a link's name occupied.

    A rename destination is refused at the route by ``path_exists``; that a leaf
    link -- working or dangling -- is reported occupied is what keeps a rename
    from landing on the link's target.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real.txt": b"TARGET"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "link.txt").symlink_to("real.txt")
    (live / "broken").symlink_to("nowhere")

    assert await storage.path_exists(community, server, RelPath("link.txt"))
    assert await storage.path_exists(community, server, RelPath("broken"))


# READING a symlink dirent. The listing sizes the LINK, not its target, so a
# read that followed the link would contradict it: ``DownloadFile.file_size``
# hands the parent listing's size to a ``Content-Length`` header while the body
# comes from the stream, and the search's per-file memory cap gates on the same
# listed size. An at-rest read of a symlink dirent is therefore refused, the
# modelled ``SymlinkRefusedError``: the same 422 ``symlink_refused`` the
# running-server browser shows, since the Worker refuses to follow a symlink on
# read. A working set cannot legitimately contain a symlink anyway (uploads
# refuse symlink members, the Worker's snapshot tar skips them, hydrate rejects
# them).
#
# The resolution of the working-set root is never in question: ``current`` IS a
# symlink (``current -> snapshots/<id>``), but ``_current_dir`` readlinks it and
# hands the resolve the already-resolved snapshot DIRECTORY as its base, so no
# component under test here is the root's own link. Containment still runs first,
# so an escaping link stays a PathTraversalError.


async def test_a_listed_symlink_never_promises_a_size_the_read_contradicts(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"big.bin": b"B" * 1000})
    (snapshot_dir(tmp_path, community, server) / "link.bin").symlink_to("big.bin")

    entries = await storage.list_dir(community, server, RelPath("."))

    listed = next(entry for entry in entries if entry.name == "link.bin")
    assert listed.size == len("big.bin")  # the link's own size, not the target's
    with pytest.raises(SymlinkRefusedError):
        await storage.read_file(community, server, RelPath("link.bin"))


async def test_open_file_stream_of_a_symlink_is_refused(tmp_path: Path) -> None:
    """The stream is the path that would emit the body under the wrong header."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"big.bin": b"B" * 1000})
    (snapshot_dir(tmp_path, community, server) / "link.bin").symlink_to("big.bin")

    with pytest.raises(SymlinkRefusedError):
        await drain(storage.open_file_stream(community, server, RelPath("link.bin")))


async def test_view_file_stream_of_a_symlink_is_refused(tmp_path: Path) -> None:
    """The pinned view reads the same way, so the export walk skips the link."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"big.bin": b"B" * 1000})
    (snapshot_dir(tmp_path, community, server) / "link.bin").symlink_to("big.bin")

    async with storage.open_working_set_view(community, server) as view:
        with pytest.raises(SymlinkRefusedError):
            await drain(view.open_file_stream(RelPath("link.bin")))


async def test_reading_a_dangling_symlink_is_refused_not_missed(
    tmp_path: Path,
) -> None:
    """A dangling link is a link, so it gets the link answer.

    The miss would make a visible-but-broken entry read as "not there". The
    Worker answers it the same way (its ``O_NOFOLLOW`` open reports ELOOP on a
    dangling link too, not ENOENT), so at rest and running agree here as well.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"x"})
    (snapshot_dir(tmp_path, community, server) / "broken").symlink_to("nowhere")

    with pytest.raises(SymlinkRefusedError):
        await storage.read_file(community, server, RelPath("broken"))


async def test_reading_an_escaping_symlink_is_still_a_traversal_refusal(
    tmp_path: Path,
) -> None:
    """Refusing the leaf must not soften containment: escape still outranks the miss.

    Containment is evaluated first, so a link out of the root keeps reporting the
    escape it is rather than being downgraded to an ordinary missing file. Not
    following the leaf makes escape strictly harder, never easier.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"x"})
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"top-secret")
    (snapshot_dir(tmp_path, community, server) / "escape").symlink_to(secret)

    with pytest.raises(PathTraversalError):
        await storage.read_file(community, server, RelPath("escape"))


async def test_reading_through_an_intermediate_symlink_is_refused(
    tmp_path: Path,
) -> None:
    """Every read path refuses an intermediate link, not just the leaf.

    The Worker refuses a link at every component while the server runs, so the
    same ``?path=alias/data`` gets 422 ``symlink_refused`` at rest too.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"real/data": b"inside"})
    live = snapshot_dir(tmp_path, community, server)
    (live / "alias").symlink_to("real")

    with pytest.raises(SymlinkRefusedError):
        await storage.read_file(community, server, RelPath("alias/data"))
    with pytest.raises(SymlinkRefusedError):
        await drain(storage.open_file_stream(community, server, RelPath("alias/data")))
    async with storage.open_working_set_view(community, server) as view:
        with pytest.raises(SymlinkRefusedError):
            await drain(view.open_file_stream(RelPath("alias/data")))


def test_version_ids_sort_chronologically_across_time_low_wrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lexicographic order of version ids must equal creation order (Section 5).

    A ``uuid1``'s ``time_low`` (the low 32 bits of the 100ns timestamp) wraps
    roughly every 429 s, so ids keyed on it sort out of creation order across a
    wrap. Mint ids across timestamps that span such a wrap and confirm the
    nanosecond-prefixed id sorts chronologically.
    """

    wrap_ns = (1 << 32) * 100  # one uuid1 time_low period, in nanoseconds
    base = 1_700_000_000 * 1_000_000_000  # an arbitrary wall-clock nanosecond base
    timestamps = [base, base + wrap_ns // 2, base + wrap_ns, base + 2 * wrap_ns]

    feed = iter(timestamps)
    monkeypatch.setattr(time, "time_ns", lambda: next(feed))
    ids = [_new_version_id() for _ in timestamps]

    assert sorted(ids) == ids  # lexicographic order == creation order


# 30 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(30 * 10 + 30)
async def test_retention_prunes_the_oldest_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pruning drops the OLDEST retained version, identified by id order (Section 5).

    Crafted, strictly increasing ids make creation order unambiguous; after writing
    past the retention bound the lowest-sorting (oldest) ids are the ones removed.
    """

    storage = FsStorage(tmp_path, version_retention=2)
    community, server = new_scope()
    await publish(storage, community, server, {"cfg": b"v0"})

    crafted = iter([f"{n:020d}-aaaaaaaa" for n in range(1, 100)])
    monkeypatch.setattr(fs_module, "_new_version_id", lambda: next(crafted))

    for i in range(1, 5):  # writes v1..v4, capturing v0..v3 as versions
        await storage.write_file(community, server, RelPath("cfg"), f"v{i}".encode())

    versions = await storage.list_file_versions(community, server, RelPath("cfg"))
    contents = [
        await storage.read_file_version(community, server, RelPath("cfg"), v.version_id)
        for v in versions
    ]
    # Only the two newest prior contents survive; the oldest (v0, v1) were pruned.
    assert contents == [b"v3", b"v2"]


def test_restore_extract_leaves_a_write_fault_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only ENAMETOOLONG is taken for a member the store cannot hold: a disk that
    refuses the write says nothing about the archive, and reaches the caller as
    itself."""

    archive = tmp_path / "backup.tar.gz"
    info = tarfile.TarInfo(name="a.txt")
    info.size = 1
    with tarfile.open(archive, mode="w:gz") as tar:
        tar.addfile(info, io.BytesIO(b"A"))
    dest = tmp_path / "out"
    dest.mkdir()

    def _disk_full(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if mode == "wb":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))
        return open(path, mode, *args, **kwargs)

    monkeypatch.setattr(fs_module, "open", _disk_full, raising=False)

    with pytest.raises(OSError) as raised:
        _extract_tar_gz_into(archive, dest, _DEFAULT_MAX_RESTORE_BYTES)
    assert (type(raised.value), raised.value.errno) == (OSError, errno.ENOSPC)


def test_restore_extract_preserves_file_mode_and_mtime(tmp_path: Path) -> None:
    """Streaming a member body out by hand still restores its mode and mtime.

    The size-bounded restore extraction writes file bodies via a plain ``open`` /
    ``write`` loop instead of ``tar.extract``, so the mode/mtime are reapplied from
    the data-filter-sanitized member, as ``tar.extract(filter="data")`` sets them.
    """

    archive = tmp_path / "backup.tar.gz"
    mtime = 1_600_000_000
    info = tarfile.TarInfo(name="run.sh")
    payload = b"#!/bin/sh\necho hi\n"
    info.size = len(payload)
    info.mode = 0o750
    info.mtime = mtime
    with tarfile.open(archive, mode="w:gz") as tar:
        tar.addfile(info, io.BytesIO(payload))

    dest = tmp_path / "out"
    dest.mkdir()
    _extract_tar_gz_into(archive, dest, _DEFAULT_MAX_RESTORE_BYTES)

    extracted = dest / "run.sh"
    assert extracted.read_bytes() == payload
    stat = extracted.stat()
    assert stat.st_mode & 0o777 == 0o750
    assert int(stat.st_mtime) == mtime


# A mutation's raw fs errnos become storage-domain outcomes. ``RelPath`` bounds
# no length. The vocabulary the mutation side maps onto:
#   over-long DESTINATION / component  -> NameTooLongError  (422 at the edge)
#   over-long SOURCE (delete, rename-from) -> NotFoundError (404, matching reads)
#   a non-directory occupying a needed parent / target -> PathOccupiedError (409),
#   pinned on both backends in test_port_contract.py


async def test_over_long_destination_on_a_mutation_is_name_too_long(
    tmp_path: Path,
) -> None:
    """A destination past NAME_MAX is a modelled 422, never a bare ENAMETOOLONG 500."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA", "d/inner": b"X"})
    rel = RelPath(_TOO_LONG)

    with pytest.raises(NameTooLongError):
        await storage.write_file(community, server, rel, b"NEW")
    with pytest.raises(NameTooLongError):
        await storage.make_dir(community, server, rel)
    with pytest.raises(NameTooLongError):
        await storage.rename_file(community, server, RelPath("f"), rel)
    with pytest.raises(NameTooLongError):
        await storage.rename_dir(community, server, RelPath("d"), rel)


async def test_over_long_source_on_a_mutation_is_a_miss(tmp_path: Path) -> None:
    """A source past NAME_MAX names nothing, so delete / rename-from is a miss (404)."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    rel = RelPath(_TOO_LONG)

    with pytest.raises(NotFoundError):
        await storage.delete_file(community, server, rel)
    with pytest.raises(NotFoundError):
        await storage.delete_dir(community, server, rel)
    with pytest.raises(NotFoundError):
        await storage.rename_file(community, server, rel, RelPath("moved"))
    with pytest.raises(NotFoundError):
        await storage.rename_dir(community, server, rel, RelPath("moved"))


async def test_retain_file_version_of_an_over_long_source_is_a_silent_no_op(
    tmp_path: Path,
) -> None:
    """An over-long retain source names nothing to retain, so it is a no-op.

    ``retain_file_version``'s contract already makes a missing file a no-op; an
    over-long name is the same miss. It shares the ``_existing_file`` precheck the
    other over-long SOURCES use, so it returns silently rather than raising the bare
    ENAMETOOLONG ``Path.is_file`` throws (which would reach the edge as a 500).
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"f": b"DATA"})
    rel = RelPath(_TOO_LONG)

    # Returns silently (no raise) and captures nothing for the unnameable path.
    await storage.retain_file_version(community, server, rel)
    assert await storage.list_file_versions(community, server, rel) == []


async def test_subtree_extent_does_not_follow_a_symlink(tmp_path: Path) -> None:
    """A link below the directory is a name, not a way in.

    A link to an ancestor would make a walk that follows it endless.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"top/a/f": b"x"})
    live = snapshot_dir(tmp_path, community, server)
    os.symlink("..", live / "top" / "a" / "up")

    assert await storage.subtree_extent(
        community, server, RelPath("top"), max_depth=129
    ) == (SubtreeExtent(depth=1, longest=len("a/up")))


@pytest.mark.parametrize("replaced_by", ["nothing", "a file", "a symlink"])
async def test_subtree_extent_leaves_out_a_directory_that_vanishes_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced_by: str
) -> None:
    """A directory gone, or no longer one, between its listing and its open.

    It is measured as the name it was listed under, and nothing below it is, as a
    listing leaves out a child that vanishes.
    """

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(
        storage,
        community,
        server,
        {"top/k/longer-name": b"x", "top/gone/deeper/a-longer-name": b"x"},
    )
    real_open = os.open

    def vanishing(
        path: str | bytes, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if dir_fd is not None and path == b"gone":
            os.rename(b"gone", b"elsewhere", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            if replaced_by == "a file":
                os.close(real_open(b"gone", os.O_CREAT | os.O_WRONLY, dir_fd=dir_fd))
            elif replaced_by == "a symlink":
                # Followed, it would add ``gone/longer-name``.
                os.symlink(b"k", b"gone", dir_fd=dir_fd)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", vanishing)

    assert await storage.subtree_extent(
        community, server, RelPath("top"), max_depth=129
    ) == (SubtreeExtent(depth=1, longest=len("k/longer-name")))


def _open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


def _deep_and_wide() -> dict[str, bytes]:
    # Ten levels deep, with a sibling directory at every level.
    chain = "top/" + "/".join(["d"] * 10)
    files = {f"{chain}/f": b"x"}
    for level in range(1, 11):
        files["top/" + "/".join(["d"] * (level - 1) + [f"s{level}", "f"])] = b"x"
    return files


async def test_subtree_extent_closes_every_descriptor_it_opens(tmp_path: Path) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, _deep_and_wide())
    before = _open_descriptors()

    extent = await storage.subtree_extent(
        community, server, RelPath("top"), max_depth=129
    )

    assert extent.depth == 10
    assert _open_descriptors() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
async def test_subtree_extent_closes_its_descriptors_when_a_level_cannot_be_opened(
    tmp_path: Path,
) -> None:
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, _deep_and_wide())
    locked = snapshot_dir(tmp_path, community, server) / "top/d/d/d/d"
    before = _open_descriptors()
    locked.chmod(0)
    try:
        with pytest.raises(PermissionError):
            await storage.subtree_extent(
                community, server, RelPath("top"), max_depth=129
            )
    finally:
        locked.chmod(0o755)

    assert _open_descriptors() == before


async def test_subtree_extent_cancelled_closes_its_descriptors_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The caller gets the cancellation at once; the walk's thread runs on to its
    # end, as a cancelled listing's does, and leaves nothing open.
    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, _deep_and_wide())
    real_scandir = os.scandir
    held: list[int] = []

    def slow(path: int) -> object:
        if isinstance(path, int):
            held.append(_open_descriptors())
            time.sleep(0.02)
        return real_scandir(path)

    before = _open_descriptors()
    monkeypatch.setattr(os, "scandir", slow)

    task = asyncio.create_task(
        storage.subtree_extent(community, server, RelPath("top"), max_depth=129)
    )
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Cancelled mid-walk, with descriptors held.
    assert held and max(held) > before
    for _ in range(200):
        if _open_descriptors() == before:
            break
        await asyncio.sleep(0.02)

    assert _open_descriptors() == before


async def test_subtree_extent_does_not_follow_a_source_swapped_for_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source resolved, then swapped for a link before the walk opens it."""

    storage = FsStorage(tmp_path)
    community, server = new_scope()
    await publish(storage, community, server, {"top/f": b"x", "other/a/b/c": b"x"})
    live = snapshot_dir(tmp_path, community, server)
    real_open = os.open

    def swapping(
        path: str | bytes | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd is None and os.path.basename(os.fspath(path)) == "top":
            os.rename(live / "top", live / "top-before")
            os.symlink("other", live / "top")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swapping)

    with pytest.raises(NotFoundError):
        await storage.subtree_extent(community, server, RelPath("top"), max_depth=129)
