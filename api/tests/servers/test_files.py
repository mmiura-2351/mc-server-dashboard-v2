"""Use-case tests for file management with state branching (Section 6.9, 6.10).

Exercises :mod:`servers.application.files` against fakes (no DB, no real Storage),
per TESTING.md Section 4. Verifies the 6.9 state matrix:

- at rest (desired=stopped, observed in {stopped, unknown}) -> Storage seam;
- running (desired=running, observed=running, worker assigned) -> control plane;
- disconnected worker on the running path -> WorkerUnavailableError;
- a transitional/mismatched state -> ServerFilesUnsettledError;

plus the edit-size cap, rollback's at-rest-only rule, and the Worker file-status
-> servers-error translation.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import errno
import gzip
import io
import logging
import lzma
import random
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import tracemalloc
import uuid
import zipfile
import zlib
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Buffer,
    Callable,
    Iterable,
    Iterator,
)
from collections.abc import Set as AbstractSet
from dataclasses import replace
from pathlib import Path
from typing import IO, BinaryIO

import pytest

from mc_server_dashboard_api.servers.adapters.author_directory import (
    IdentityAuthorDirectory,
)
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.application import files, platform_properties
from mc_server_dashboard_api.servers.application.files import (
    MAX_EDIT_BYTES,
    MAX_SEARCH_RESULTS,
    MAX_SEARCH_SCANNED,
    MAX_UPLOAD_BYTES,
    DeleteFile,
    DownloadFile,
    ListDir,
    ListFileVersions,
    MakeDir,
    ReadFile,
    ReadFileVersion,
    RenameFile,
    RollbackFile,
    SearchFiles,
    UploadFile,
    WriteFile,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    FileAccessReason,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    FileEntry as OutcomeFileEntry,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    FileListing as OutcomeFileListing,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    FileAlreadyExistsError,
    FileTooLargeError,
    InvalidFilePathError,
    PlatformManagedKeyError,
    ServerAssignedError,
    ServerFileNotFoundError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    ServerNotStoppedError,
    UnreadableArchiveError,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    ArchiveTally,
    FileEntry,
    FileEntryKind,
    FileStore,
    FileVersion,
    SubtreeExtent,
    VersionOrigin,
)
from mc_server_dashboard_api.servers.domain.server_properties import (
    changed_platform_managed_keys,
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
from mc_server_dashboard_api.storage.adapters.fs import _write_tar_gz
from mc_server_dashboard_api.storage.domain.errors import PathTraversalError
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import RelPath
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests import gzip_shapes
from tests.identity.fakes import FakeUnitOfWork as IdentityFakeUnitOfWork
from tests.servers import archive_cap_shapes
from tests.servers.executor_starvation import (
    IN_FLIGHT,
    InFlight,
    assert_default_executor_free,
)
from tests.servers.fakes import FakeControlPlane, FakeUnitOfWork
from tests.servers.streamed_upload import FaultingSpool, ThreadRecordingSpool
from tests.storage.conftest import build_harness
from tests.storage.helpers import (
    INVALID_SPARSE_LAYOUTS,
    SPARSE_EXTENSION_CUTS,
    drain,
    tar_cut_in_a_sparse_extension_block,
    tar_stream,
    tar_with_an_invalid_sparse_layout,
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)

# A directory that knows no user, for the history listings below.
_NO_USERS = IdentityAuthorDirectory(IdentityFakeUnitOfWork())


def _canonical(rel_path: str) -> str:
    """``rel_path`` as production keys it, through the adapter's own value object.

    ``StorageFileStoreAdapter`` builds a ``RelPath`` from the raw string before
    every Storage call, and ``RelPath`` normalises away ``.`` components and
    redundant separators -- so ``"./"`` is the root and ``"world/"``, ``"./world"``
    and ``"world//"`` are all ``world``. Deciding a directory's existence on the
    raw string instead refuses those aliases, which is #2887's divergence in the
    opposite direction: a false red rather than a false green, but an infidelity
    either way. Reused rather than re-derived, so the fake cannot drift from the
    rule it is modelling. A traversal rejection is translated exactly as the
    adapter's ``_rel_path`` translates it, so no storage error crosses back into
    the servers layer.
    """

    try:
        return RelPath(rel_path).value
    except PathTraversalError as exc:
        raise InvalidFilePathError(rel_path) from exc


def _canonical_names(names: Iterable[str]) -> set[str]:
    """The seeded names as production keys them, for a membership test.

    Both sides of the test go through :func:`_canonical`, never just the lookup:
    the seeds are typed by hand and carry the same aliases a caller does (this
    file seeds the root as ``""`` in one test and as ``"."`` in the rest), so
    normalising one side alone would leave an alias-seeded name unanswerable under
    the name production resolves it to. Every decision in this fake is made this
    way, the two dir-zip streams included since issue #2976 -- they reach it
    through ``list_dir``, which is the gate production opens them with.
    """

    return {_canonical(name) for name in names}


def _seeded_key(
    names: Iterable[str], path: str, *, container: str, holds: str
) -> str | None:
    """The seeded spelling that ``path`` -- already canonical -- names.

    The membership question and the entry to act on are not the same thing: a
    seed is typed by hand and may be an alias of the name a caller uses, so a
    mutation has to reach the entry that EXISTS (``files["./notes.txt"]`` is the
    file a delete removes and a write overwrites) the way production acts on the
    one dirent every spelling resolves to. ``None`` when nothing is seeded there,
    which each caller reports as its own kind of miss.

    Two canonical-equivalent spellings in one container are a SEEDING MISTAKE,
    not a state to model, and this refuses them loudly rather than choosing
    between them -- ``container`` and ``holds`` name what the refusal is about.
    Production holds ONE thing at a canonical path, so there is no second entry
    for a pick to be right about, and picking would answer out of a dict's
    insertion order or a set's hash order: the same seed resolving differently
    from run to run, which is the worst failure to debug because it reads as a
    flake and gets re-run rather than investigated (issue #3032, generalising the
    refusal PR #3031 gave the version ring).
    """

    keys = [name for name in names if _canonical(name) == path]
    if len(keys) > 1:
        raise AssertionError(
            f"{container} seeded under {len(keys)} spellings of one path: "
            f"{sorted(keys)!r} all name {path!r}, which has ONE {holds} at the "
            "real seam -- seed it under a single spelling"
        )
    return keys[0] if keys else None


class FakeFileStore(FileStore):
    """In-memory authoritative-copy file store keyed by rel_path."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.dirs: dict[str, list[FileEntry]] = {}
        self.versions: dict[str, list[str]] = {}
        # Retained version bytes keyed by (rel_path, version_id), so a test can
        # round-trip write -> history -> rollback against the real Storage
        # retain-before-overwrite semantics the adapter provides (FR-FILE-3).
        self.version_bytes: dict[tuple[str, str], bytes] = {}
        self._version_seq = 0
        self.writes: list[tuple[str, bytes]] = []
        # Authoritative bytes retained via retain_if_changed (the running-edit
        # snapshot dedup, #351), so a test can assert N identical snapshots retain
        # exactly one version.
        self.retained: list[tuple[str, bytes]] = []
        self.rollbacks: list[tuple[str, str]] = []
        self.deleted_files: list[str] = []
        self.deleted_dirs: list[str] = []
        self.renamed_dirs: list[tuple[str, str]] = []
        self.made_dirs: list[str] = []
        self.read_paths: list[str] = []
        self.missing = False
        self.bad_path = False
        # Leaf symlink dirents (issue #2429): the real seam REFUSES list_dir / read
        # on one (post #2432), but delete_file acts on the dirent and succeeds. A
        # path in ``symlink_through`` carries a link at an INTERMEDIATE component,
        # which the adapter refuses on EVERY op, delete included -- so the route's
        # delete dispatch cannot slip such a path past the adapter's enforcement.
        self.symlink_leaves: set[str] = set()
        self.symlink_through: set[str] = set()
        # Self-looping symlink dirents (``loop -> loop``). Unlike every other link
        # shape these are NOT refused: the adapter's resolve leaves a loop literal
        # (a non-strict realpath cannot follow it), so no symlink refusal fires and
        # ELOOP lands in the errno sets that mean "nothing listable/readable here"
        # -- a plain MISS from list_dir, read_file and open_file_stream alike. The
        # name is nonetheless occupied (``path_exists`` lstats the dirent), and the
        # mutations split: delete_file unlinks the dirent, rename refuses it. An
        # uploaded tar can plant one (``filter="data"`` permits an internal
        # relative symlink), so this is reachable from the product, not only over
        # SSH (issue #2817).
        self.symlink_loops: set[str] = set()

    def validate_rel_path(self, rel_path: str) -> str:
        # The seam's string-level rule IS the canonicaliser every decision below
        # uses -- ``StorageFileStoreAdapter.validate_rel_path`` is the same
        # ``RelPath`` construction its other methods make. A hand-rolled
        # ``PurePosixPath`` check was a second rule that disagreed with it: it
        # passed a C0/DEL control character through this first gate, leaving it to
        # be refused later inside ``list_dir``, where production refuses it here
        # (issue #2975).
        return _canonical(rel_path)

    async def read_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        self.read_paths.append(rel_path)
        if self.bad_path:
            raise InvalidFilePathError(rel_path)
        path = _canonical(rel_path)
        if path in _canonical_names([*self.symlink_leaves, *self.symlink_through]):
            # A symlink at ANY component is refused by the real seam (#2432) on a
            # read exactly as on a listing -- the leaf link included, since reading
            # it would serve the target's bytes under the link's name. Modelled
            # here so a guard that takes a baseline read cannot pass under the
            # fake where the adapter would refuse it (issue #2809 review).
            raise InvalidFilePathError(rel_path, reason="symlink_refused")
        key = _seeded_key(self.files, path, container="files", holds="file")
        if key is None:
            # A loop is inside this miss rather than beside it: ELOOP is one of the
            # errnos the adapter reads as "no readable file" (issue #2817).
            raise ServerFileNotFoundError(str(server_id.value))
        if max_bytes is not None and len(self.files[key]) > max_bytes:
            raise FileTooLargeError(rel_path)
        return self.files[key]

    def open_file_stream(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        # Yield the seeded file in fixed-size chunks so a multi-chunk file
        # surfaces as more than one yield (the bounded-memory contract, #265).
        chunk = 4

        async def _gen() -> AsyncIterator[bytes]:
            if self.bad_path:
                raise InvalidFilePathError(rel_path)
            path = _canonical(rel_path)
            if path in _canonical_names([*self.symlink_leaves, *self.symlink_through]):
                raise InvalidFilePathError(rel_path, reason="symlink_refused")
            key = _seeded_key(self.files, path, container="files", holds="file")
            if key is None:
                raise ServerFileNotFoundError(str(server_id.value))
            data = self.files[key]
            for i in range(0, len(data), chunk):
                yield data[i : i + chunk]

        return _gen()

    async def list_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileEntry]:
        # The adapter builds its ``RelPath`` before Storage resolves anything, so
        # the refusal is the FIRST gate here too -- ahead of the symlink refusal and
        # the ``missing`` miss, which is the order production gates in
        # (``StorageFileStoreAdapter.list_dir``). The canonical form has to be in
        # hand this early anyway: the dirents below are named paths, and deciding
        # them on the raw string missed an aliased link where production refuses it.
        path = _canonical(rel_path)
        if path in _canonical_names([*self.symlink_leaves, *self.symlink_through]):
            # A symlink at any component is refused by the real seam (#2432), the
            # same 422 whether the link is the leaf or an intermediate one.
            raise InvalidFilePathError(rel_path, reason="symlink_refused")
        if path in _canonical_names(self.symlink_loops):
            # ELOOP is in the listing's "nothing listable here" errno set, so a
            # loop MISSES rather than being refused like every other link (#2817).
            raise ServerFileNotFoundError(str(server_id.value))
        if self.missing:
            raise ServerFileNotFoundError(str(server_id.value))
        # BOTH sides canonical: ``dirs`` keys are typed by hand and carry the same
        # aliases the lookup does (the root is seeded as ``""`` in one test here
        # and as ``"."`` in the rest), so normalising only the lookup would leave
        # an alias-seeded directory unanswerable under the name it resolves to.
        # Resolved to the ONE seeded key rather than through a canonical-keyed
        # VIEW of the whole container: a view built by comprehension drops one of
        # two equivalent keys by insertion order, which is the same arbitrary pick
        # in a quieter shape -- the dropped seed never surfaces at all, so it reads
        # as a product bug rather than a seeding one (issue #3032).
        key = _seeded_key(self.dirs, path, container="dirs", holds="directory")
        if path != "." and key is None:
            # A non-root path that is not a seeded directory is a MISS at the real
            # seam, never an empty listing: gone, a plain file, or reached through
            # one all raise NotFoundError, which StorageFileStoreAdapter surfaces
            # as ServerFileNotFoundError (#2394, #2867). The refusal is
            # unconditional -- a permissive-by-default opt-out is what let the
            # divergence survive here after #2885 closed it in fakes.py (#2887).
            # The ROOT is the exemption and still lists, empty included. The #205
            # posture (an UNPUBLISHED server lists [] for EVERY path) is broader
            # and deliberately not modelled: this fake has no unpublished state.
            raise ServerFileNotFoundError(str(server_id.value))
        return [] if key is None else self.dirs[key]

    async def path_exists(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> bool:
        # A name is occupied by a seeded file or a seeded directory; the root is
        # always there. Deliberately NOT derived from ``list_dir``: the real seam
        # answers this one without a listing (issue #2426), because a listing
        # refuses a symlink the name is nonetheless occupied by.
        if self.bad_path:
            raise InvalidFilePathError(rel_path)
        path = _canonical(rel_path)
        return path == "." or path in _canonical_names(
            [
                *self.files,
                *self.dirs,
                # A link occupies its name whatever it points at -- a loop
                # included, which nothing can list or read (issue #2426, #2817).
                *self.symlink_leaves,
                *self.symlink_loops,
            ]
        )

    async def write_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes | BinaryIO,
        origin: VersionOrigin | None = None,
    ) -> None:
        if self.bad_path:
            raise InvalidFilePathError(rel_path)
        if not isinstance(content, bytes):
            # Off the loop, as both Storage adapters read a file.
            content = await asyncio.to_thread(content.read)
        path = _canonical(rel_path)
        if path == ".":
            # The root names a directory, not a file: both backends refuse it with
            # ``PathTraversalError`` ahead of any write (issue #542), which the
            # adapter surfaces as ``InvalidFilePathError``. Storing it would hold a
            # file named ``.`` (issue #3091).
            raise InvalidFilePathError(rel_path)
        # The file a spelling names, or the canonical form when it names nothing
        # yet: a write lands ON the seeded entry rather than beside it under the
        # caller's spelling, since production has one file there either way.
        key = _seeded_key(self.files, path, container="files", holds="file") or path
        # Mirror Storage.write_file: retain the prior content as a version
        # (newest-first) before overwriting, so the running-edit snapshot and the
        # at-rest edit both produce a recoverable version (FR-FILE-3).
        if key in self.files:
            self._version_seq += 1
            version_id = f"v{self._version_seq}"
            history = self._version_key(path)
            self.version_bytes[(history, version_id)] = self.files[key]
            self.versions.setdefault(history, []).insert(0, version_id)
        self.files[key] = content
        self.writes.append((rel_path, content))

    async def retain_if_changed(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
    ) -> str | None:
        if self.bad_path:
            raise InvalidFilePathError(rel_path)
        path = _canonical(rel_path)
        # Mirror Storage.retain_file_version: retain the current authoritative
        # bytes as a version unless they equal the newest retained version, and
        # treat a missing authoritative copy as a no-op (#351). Never mutates
        # ``current/``.
        key = _seeded_key(self.files, path, container="files", holds="file")
        if key is None:
            return None
        existing = self._history(path)
        if existing:
            newest = existing[0]
            # The newest id and its bytes are joined on the canonical path, not on
            # the spelling each happens to be seeded under: production compares the
            # authoritative copy against the newest member of the one ring the path
            # names (``FsStorage._matches_newest_version``), so a history at ``f``
            # whose bytes sit at ``./f`` is one version, not a miss that churns a
            # spurious second copy into the ring.
            if self._retained(path, newest) == self.files[key]:
                return None
        self._version_seq += 1
        version_id = f"v{self._version_seq}"
        history = self._version_key(path)
        self.version_bytes[(history, version_id)] = self.files[key]
        self.versions.setdefault(history, []).insert(0, version_id)
        self.retained.append((rel_path, self.files[key]))
        return version_id

    async def record_origin(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin,
    ) -> None:
        # This fake lists no origins (``list_versions``), so it keeps none.
        return None

    async def delete_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        origin: VersionOrigin | None = None,
    ) -> None:
        if self.bad_path:
            raise InvalidFilePathError(rel_path)
        path = _canonical(rel_path)
        if path in _canonical_names(self.symlink_through):
            # The adapter refuses a mutation reached through an intermediate link
            # (#2432), so the route's delete dispatch does not defeat it (#2429).
            raise InvalidFilePathError(rel_path, reason="symlink_refused")
        # Resolved over the UNION because that is where the pick lived: the two
        # sets are searched as one dirent table, so a duplicate ACROSS them is
        # refused here too -- a name carries one dirent, and a link is either a
        # loop or it is not. The stakes are higher than a wrong read: the discard
        # below removes the spelling that was resolved, so a surviving twin would
        # leave a deleted name still answering ``path_exists`` (issue #3032).
        dirent = _seeded_key(
            [*self.symlink_leaves, *self.symlink_loops],
            path,
            container="symlink_leaves/symlink_loops",
            holds="dirent",
        )
        if dirent is not None:
            # A leaf symlink is unlinked as the dirent it is, a looping one
            # included (#2429) -- the dirent that EXISTS, whatever spelling the
            # caller reached it by.
            self.symlink_leaves.discard(dirent)
            self.symlink_loops.discard(dirent)
            self.deleted_files.append(rel_path)
            return
        key = _seeded_key(self.files, path, container="files", holds="file")
        if key is None:
            raise ServerFileNotFoundError(str(server_id.value))
        del self.files[key]
        self.deleted_files.append(rel_path)

    async def delete_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        # The same membership the listing decides on, canonical on both sides: the
        # adapter builds one ``RelPath`` per call, so a directory that LISTS under
        # a spelling deletes under it too (issue #2975).
        if _canonical(rel_path) not in _canonical_names(self.dirs):
            raise ServerFileNotFoundError(str(server_id.value))
        self.deleted_dirs.append(rel_path)

    async def rename_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        source = _canonical(from_path)
        # Both paths are ``RelPath``-built as the arguments of one Storage call, so
        # an unusable destination is refused before Storage is reached -- the same
        # gate order ``rename_dir`` pins.
        destination = _canonical(to_path)
        if source in _canonical_names([*self.symlink_leaves, *self.symlink_loops]):
            # Rename is one of the mutations a leaf link refuses outright (#2429).
            raise InvalidFilePathError(from_path, reason="symlink_refused")
        key = _seeded_key(self.files, source, container="files", holds="file")
        if key is None:
            raise ServerFileNotFoundError(str(server_id.value))
        # An occupied destination is OVERWRITTEN, as the real seam does it (fs
        # ``os.rename``, the object backend's copy): the never-clobber 409 is
        # ``RenameFile``'s pre-check, and a refusal here as well would keep
        # ``test_rename_existing_destination_is_conflict`` green with that
        # pre-check deleted. Landing on the seeded spelling, as ``write_file``
        # does, is what keeps two spellings of one path out of ``files`` (#3071).
        taken = _seeded_key(self.files, destination, container="files", holds="file")
        self.files[taken or destination] = self.files.pop(key)

    async def rename_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        source = _canonical(from_path)
        # The adapter builds a ``RelPath`` for BOTH paths as the arguments of one
        # Storage call, so an unusable destination is refused before Storage is
        # reached -- ahead of the missing-source miss below, which is the order
        # pinned here.
        self.validate_rel_path(to_path)
        if source not in _canonical_names(self.dirs):
            raise ServerFileNotFoundError(str(server_id.value))
        self.renamed_dirs.append((from_path, to_path))

    async def subtree_extent(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_depth: int,
    ) -> SubtreeExtent:
        # Measured under the shared seam contract (tests/contracts/
        # server_file_store.py), on the shared fake and both adapters, so this
        # fake keeps no second copy of it: a case that grows a moved directory
        # here uses the shared fake.
        raise AssertionError(
            "subtree_extent is pinned on tests.servers.fakes.FakeFileStore"
        )

    async def make_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        if self.bad_path:
            raise InvalidFilePathError(rel_path)
        # The adapter builds a ``RelPath`` here as everywhere else, so an unusable
        # path is refused rather than recorded. This fake records the call instead
        # of creating the directory, so the gate is the whole of what it models.
        _canonical(rel_path)
        self.made_dirs.append(rel_path)

    def download_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        return self._download_dir_gen(community_id, server_id, rel_path, extra=[])

    def export_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        extra: list[tuple[str, bytes]],
    ) -> AsyncIterator[bytes]:
        return self._download_dir_gen(community_id, server_id, rel_path, extra=extra)

    async def tally_export(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        extra: list[tuple[str, bytes]],
        max_members: int,
        max_bytes: int,
    ) -> ArchiveTally:
        # Only the export counts its archive, and its tests use the shared fake.
        raise AssertionError(
            "tally_export is pinned on tests.servers.fakes.FakeFileStore"
        )

    async def _download_dir_gen(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        *,
        extra: list[tuple[str, bytes]],
    ) -> AsyncIterator[bytes]:
        # ONE body for both dir-zip streams because production builds them from
        # one: ``StorageFileStoreAdapter.download_dir`` and ``.export_dir`` both
        # return its ``_download_dir_gen``, differing only in the ``extra``
        # entries appended after the subtree. Two bodies here let ``download_dir``
        # stream placeholder bytes and ``export_dir`` zip every seeded file
        # whatever ``rel_path`` named (issue #3091). A generator, as the adapter's
        # is, so nothing is decided until the caller pulls the first chunk.
        #
        # The gate is the walk's first listing, of ``rel_path`` itself. The
        # adapter's body opens with a LISTING -- ``view.list_dir(_rel_path(
        # rel_path))`` on the pinned working set -- whose miss is
        # ``ServerFileNotFoundError`` and whose refusal is ``InvalidFilePathError``
        # before a byte of zip exists, and the Port states the view's miss and
        # refusal sets are exactly ``FileStore.list_dir``'s. So the faithful gate
        # is this fake's own ``list_dir``: reused rather than restated, no third
        # path rule beside the one #2975 left (issue #2976). Production lists the
        # root once more AHEAD of the walk only because ``_walk_files`` skips a
        # directory that misses or is refused on descent (#2394, #2427); this walk
        # does not model that skip, so its first listing refuses on its own.
        path = _canonical(rel_path)
        base = "" if path == "." else path
        buf = io.BytesIO()
        # Deflated, as the adapter opens its ``ZipFile``.
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            # ``_walk_files``' walk over this fake's listings: each level's files
            # zipped as met, its subdirectories pushed onto a stack and so descended
            # after the files in reverse listing order. Arcnames are relative to
            # ``rel_path`` -- "the zip contains the subtree itself, not the path
            # leading to it".
            stack = [base]
            while stack:
                current = stack.pop()
                entries = await self.list_dir(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=current or ".",
                )
                for entry in entries:
                    child = f"{current}/{entry.name}" if current else entry.name
                    if entry.kind is FileEntryKind.DIRECTORY:
                        stack.append(child)
                        continue
                    key = _seeded_key(
                        self.files, child, container="files", holds="file"
                    )
                    if key is None:
                        # A listed member no read serves is skipped, not fatal:
                        # the adapter ``continue``s on the member's miss or refusal.
                        continue
                    zf.writestr(
                        child[len(base) + 1 :] if base else child, self.files[key]
                    )
            for arcname, content in extra:
                zf.writestr(arcname, content)
        yield buf.getvalue()

    def _history_key(self, path: str) -> str | None:
        """The one ``versions`` key for ``path`` (canonical), or ``None``.

        ONE history per canonical path, because that is the identity the real
        version store has: both backends address the ring by ``rel_path.parts`` --
        a directory under ``versions/`` for fs (``FsStorage._versions_dir``) and the
        matching key prefix for the object backend
        (``ObjectStorage._versions_prefix``) -- so two spellings of one path name
        the same ring.

        Two canonical-equivalent keys are therefore a SEEDING MISTAKE, not a state
        to model, and :func:`_seeded_key` refuses them loudly rather than choosing
        between them. Merging them instead would have to invent an order the model
        does not define: ``{"f": ["v1"], "./f": ["v2"]}`` reads as ``["v1", "v2"]``
        or ``["v2", "v1"]`` purely by which spelling was typed first, and a pin on
        either is a pin on nothing.

        ``version_bytes`` answers the neighbouring question on its COMPOUND key:
        ``("f", "v1")`` and ``("./f", "v2")`` are two ids in ONE ring, which
        production holds happily, so :meth:`_retained` keeps them. Only ONE id
        under two spellings is the same seeding mistake, and is refused there.
        """

        return _seeded_key(self.versions, path, container="versions", holds="history")

    def _version_key(self, path: str) -> str:
        """The key a NEW retention appends to for ``path`` (canonical).

        The seeded spelling when a test typed one, the canonical form otherwise,
        so a retention lands on the history that already exists rather than
        starting a second one beside it.
        """

        return self._history_key(path) or path

    def _history(self, path: str) -> list[str]:
        """The version ids recorded for ``path`` (canonical), newest-first.

        The ring the canonical path names, under whatever spelling it was seeded
        with; the writers keep each list newest-first.
        """

        key = self._history_key(path)
        return [] if key is None else self.versions[key]

    def _retained(self, path: str, version_id: str) -> bytes | None:
        """The bytes retained for ``path`` (canonical) at ``version_id``.

        Matched on the COMPOUND key, both halves at once. The id is a member of the
        ring the canonical path names (``versions/<parts>/<id>`` in both backends),
        so resolving the path half to ONE spelling first and then looking the id up
        inside it reports a version missing that is really there -- and, resolved out
        of a set, could do it differently from run to run, which reads as a flake
        rather than as the divergence it is.

        Resolved over the ``version_bytes`` keys rather than over ``versions``: a
        test can seed retained bytes without a history list (and does), so the
        version read has to answer from what is actually there.

        The refusal :func:`_seeded_key` carries applies PER ID, which is what the
        compound key makes it mean here: two ids under two spellings are two
        members of one ring and stay legal, while one id under two spellings is a
        single version holding two different sets of bytes -- which
        ``versions/<parts>/<id>`` cannot be in either backend (issue #3032).
        """

        names = [
            stored
            for stored, stored_id in self.version_bytes
            if stored_id == version_id
        ]
        key = _seeded_key(
            names,
            path,
            container=f"version_bytes at {version_id!r}",
            holds="retained version",
        )
        return None if key is None else self.version_bytes[(key, version_id)]

    async def list_versions(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileVersion]:
        path = _canonical(rel_path)
        return [
            FileVersion(
                version_id=version_id,
                size=len(self._retained(path, version_id) or b""),
                origin=None,
            )
            for version_id in self._history(path)
        ]

    async def read_version(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        max_bytes: int | None = None,
    ) -> bytes:
        # Mirror Storage.read_file_version: serve the retained bytes; an unknown
        # (rel_path, version_id) is a missing version (404).
        data = self._retained(_canonical(rel_path), version_id)
        if data is None:
            raise ServerFileNotFoundError(str(server_id.value))
        if max_bytes is not None and len(data) > max_bytes:
            raise FileTooLargeError(rel_path)
        return data

    async def rollback(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin | None = None,
    ) -> None:
        self.rollbacks.append((rel_path, version_id))
        # Restore the retained bytes through write_file so rollback is itself
        # reversible (Storage.rollback_file semantics), matching the adapter.
        data = self._retained(_canonical(rel_path), version_id)
        if data is not None:
            await self.write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                content=data,
            )


def _server(
    *,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    desired: DesiredState,
    observed: ObservedState,
    worker: uuid.UUID | None = None,
) -> Server:
    return Server(
        id=ServerId(server_id),
        community_id=CommunityId(community_id),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=desired,
        observed_state=observed,
        observed_at=_NOW,
        assigned_worker_id=None if worker is None else WorkerId(worker),
        created_at=_NOW,
        updated_at=_NOW,
    )


def _seed(uow: FakeUnitOfWork, server: Server) -> None:
    uow.servers.seed(server)


# --- the fake's own directory contract (issue #2887) -----------------------


async def test_file_store_list_dir_on_an_unknown_directory_reports_not_found() -> None:
    # ``StorageFileStoreAdapter.list_dir`` translates Storage's ``NotFoundError``
    # into ``ServerFileNotFoundError``, and both backends raise it for a non-root
    # path that lists nothing -- gone, a plain file, or reached through one
    # (``FsStorage._list_dir`` via ``_list_entries``, ``ObjectStorage.list_dir``'s
    # empty-prefix miss). Answering ``[]`` there instead is the forgiving
    # direction: ``_path_is_dir`` never reaches its not-found fallback, so every
    # caller that branches file-vs-directory takes the directory branch whatever
    # the test intended (#2867). Pinned against the live backends in
    # ``tests/storage/test_port_contract.py``.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["world/level.dat"] = b"x"

    with pytest.raises(ServerFileNotFoundError):
        await store.list_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="nope",
        )

    # A seeded file is not a directory either, for the same reason.
    with pytest.raises(ServerFileNotFoundError):
        await store.list_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="world/level.dat",
        )


@pytest.mark.parametrize("root", ["", ".", "./"])
async def test_file_store_list_dir_on_the_root_is_empty_not_a_miss(root: str) -> None:
    # The other half of the same contract: the ROOT always lists, empty included
    # -- an empty working set is empty, not missing (``ObjectStorage.list_dir``
    # guards its miss with ``and sub``; the fs backend's listing of the snapshot
    # root has nothing to miss) -- so the refusal above must not swallow it. EVERY
    # spelling ``RelPath`` normalises to empty ``parts``, and the empty one is
    # reachable rather than theoretical: ``?path=`` reaches ``ListDir`` verbatim
    # (``path: Annotated[str, Query()] = "."`` in servers/api/files.py).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()

    assert (
        await store.list_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=root,
        )
        == []
    )


@pytest.mark.parametrize("alias", ["world", "world/", "./world", "world//"])
async def test_file_store_list_dir_answers_every_spelling_of_a_directory(
    alias: str,
) -> None:
    # The refusal above must not fire on a path production would have RESOLVED to
    # a seeded directory. ``StorageFileStoreAdapter`` builds a ``RelPath`` before
    # every call and ``RelPath`` normalises away ``.`` components and redundant
    # separators, so all four spellings reach the backends as ``world``. Deciding
    # on the raw string refuses three of them -- the divergence #2887 closed, in
    # the opposite direction: a false red rather than a false green, but an
    # infidelity either way.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    entry = FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)
    store.dirs["world"] = [entry]

    assert await store.list_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=alias,
    ) == [entry]


async def test_file_store_list_dir_answers_a_directory_seeded_under_an_alias() -> None:
    # Both sides are canonicalised, not just the lookup: a ``dirs`` key is typed by
    # hand too, and this file already seeds the root as ``""`` in one test and as
    # ``"."`` in the rest. Normalising only the lookup would leave an alias-seeded
    # directory unanswerable under the name production resolves it to.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    entry = FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)
    store.dirs["./world/"] = [entry]

    assert await store.list_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world",
    ) == [entry]


async def test_file_store_list_dir_refuses_a_symlink_under_every_spelling() -> None:
    # The last raw comparison in the fake (issue #2975): the listing decided its
    # symlink refusal on the raw string, so an aliased link MISSED here where
    # production resolves the spelling first and then refuses the link it finds
    # (#2432). The leaf and the intermediate link are both pinned; the LOOP is not,
    # because it misses either way -- raw or canonical, ``list_dir`` answers the
    # same ``ServerFileNotFoundError``, so a pin there would redden for nothing.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_leaves.add("alias")
    store.symlink_through.add("alias/inner")

    with pytest.raises(InvalidFilePathError):
        await store.list_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="./alias",
        )
    with pytest.raises(InvalidFilePathError):
        await store.list_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="alias//inner",
        )


@pytest.mark.parametrize("alias", ["world", "world/", "./world", "world//"])
async def test_file_store_delete_dir_answers_every_spelling_of_a_directory(
    alias: str,
) -> None:
    # The aliasing the listing already answers, on the mutation that follows it:
    # ``StorageFileStoreAdapter.delete_dir`` builds its ``RelPath`` from the raw
    # string exactly as ``list_dir`` does, so all four spellings reach the backends
    # as ``world`` and delete it. Deciding on the raw string instead 404s three of
    # them -- a directory that LISTS under a spelling and is then missing at the
    # delete, which is a divergence the fake invents (issue #2975). The recorded
    # path stays the argument as passed, like every other observation list here.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)]

    await store.delete_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=alias,
    )

    assert store.deleted_dirs == [alias]


async def test_file_store_delete_dir_answers_a_directory_seeded_under_an_alias() -> (
    None
):
    # BOTH sides canonical, the same half the listing pins: a ``dirs`` key is typed
    # by hand, so normalising only the lookup would leave an alias-seeded directory
    # undeletable under the name production resolves it to.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["./world/"] = [
        FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)
    ]

    await store.delete_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world",
    )

    assert store.deleted_dirs == ["world"]


@pytest.mark.parametrize("alias", ["world", "world/", "./world", "world//"])
async def test_file_store_rename_dir_answers_every_spelling_of_a_directory(
    alias: str,
) -> None:
    # Same rule again on the other directory mutation: the adapter canonicalises
    # the source before Storage sees it, so every spelling of a seeded directory
    # renames rather than 404ing (issue #2975).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)]

    await store.rename_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path=alias,
        to_path="new_world",
    )

    assert store.renamed_dirs == [(alias, "new_world")]


async def test_file_store_rename_dir_answers_a_directory_seeded_under_an_alias() -> (
    None
):
    # The seeded-key half of the same rule, as for the listing and the delete.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["./world/"] = [
        FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)
    ]

    await store.rename_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="world",
        to_path="new_world",
    )

    assert store.renamed_dirs == [("world", "new_world")]


async def test_file_store_rename_dir_refuses_a_bad_destination_before_a_miss() -> None:
    # ``StorageFileStoreAdapter.rename_dir`` builds a ``RelPath`` for BOTH paths as
    # the arguments of one Storage call, so a destination that cannot be a rel_path
    # is refused before Storage is reached -- ahead of the missing-source miss it
    # would otherwise report. A missing source therefore still surfaces the 422
    # here, and that ordering is what pins the destination's gate.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()

    with pytest.raises(InvalidFilePathError):
        await store.rename_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="ghost",
            to_path="../escape",
        )


@pytest.mark.parametrize(
    "alias",
    [
        "world",
        "world/",
        "./world",
        "world//",
        "world/level.dat",
        "./world/level.dat",
        "world//level.dat",
    ],
)
async def test_file_store_path_exists_answers_every_spelling_of_a_seeded_name(
    alias: str,
) -> None:
    # ``path_exists`` is the never-clobber probe a rename consults, so answering
    # ``False`` for a name that IS taken under another spelling is the forgiving
    # direction: production canonicalises through the same ``RelPath`` and reports
    # the name occupied (issue #2975).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)]
    store.files["world/level.dat"] = b"x"

    assert (
        await store.path_exists(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=alias,
        )
        is True
    )


@pytest.mark.parametrize("root", ["", ".", "./"])
async def test_file_store_path_exists_answers_the_root_under_every_spelling(
    root: str,
) -> None:
    # The root is always occupied, and EVERY spelling ``RelPath`` normalises to
    # empty ``parts`` is the root -- ``"./"`` included, which the raw membership
    # test missed even though the listing already answers it.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()

    assert (
        await store.path_exists(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=root,
        )
        is True
    )


async def test_file_store_path_exists_answers_a_name_seeded_under_an_alias() -> None:
    # BOTH sides canonical for every source the probe consults -- the seeded files
    # and directories, and the symlink dirents that occupy their name whatever they
    # point at (issues #2426, #2817).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["./notes.txt"] = b"x"
    store.dirs["./world/"] = []
    store.symlink_leaves.add("./alias")
    store.symlink_loops.add("./loop")

    for name in ("notes.txt", "world", "alias", "loop"):
        assert (
            await store.path_exists(
                community_id=CommunityId(community),
                server_id=ServerId(server_id),
                rel_path=name,
            )
            is True
        )


@pytest.mark.parametrize(
    "bad",
    [
        "../escape",
        "/etc/passwd",
        "a/../../escape",
        "wor\x00ld",
        "world/lev\x7fel.dat",
        "log\rinject",
    ],
)
def test_file_store_validate_rel_path_refuses_what_production_refuses(bad: str) -> None:
    # One path rule, not two (issue #2975). The seam's pre-rejection is the same
    # ``RelPath`` construction ``StorageFileStoreAdapter.validate_rel_path`` makes,
    # so it refuses a C0/DEL control character as well as an absolute path and a
    # ``..`` component. A hand-rolled ``PurePosixPath`` check let the control
    # characters through this first gate and left them to be refused later, inside
    # ``list_dir``'s canonicaliser -- production refuses them here. The traversal
    # inputs are the adapter's own, from
    # ``test_file_store_adapter.py::test_validate_rel_path_rejects_traversal``.
    store = FakeFileStore()

    with pytest.raises(InvalidFilePathError):
        store.validate_rel_path(bad)


async def test_file_store_read_file_answers_every_spelling_of_a_seeded_file() -> None:
    # The reviewer's case for PR #3031: production reads ``./world/level.dat`` and
    # ``world/level.dat`` as one file, because the adapter builds a ``RelPath``
    # before every Storage call. Both sides go through it -- the lookup (the clean
    # seed, read under an alias) and the seeded key (the alias seed, read under the
    # name production resolves it to).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["world/level.dat"] = b"clean"
    store.files["./notes.txt"] = b"alias"

    assert (
        await store.read_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="./world/level.dat",
        )
        == b"clean"
    )
    assert (
        await store.read_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="notes.txt",
        )
        == b"alias"
    )


async def test_file_store_open_file_stream_answers_every_spelling() -> None:
    # The per-file STREAM is the probe ``_path_is_dir`` settles a file on, so it
    # has to agree with ``read_file`` about what a spelling names (issue #2817).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["world/level.dat"] = b"clean"
    store.files["./notes.txt"] = b"alias"

    async def _drain(rel_path: str) -> bytes:
        return b"".join(
            [
                chunk
                async for chunk in store.open_file_stream(
                    community_id=CommunityId(community),
                    server_id=ServerId(server_id),
                    rel_path=rel_path,
                )
            ]
        )

    assert await _drain("./world/level.dat") == b"clean"
    assert await _drain("notes.txt") == b"alias"


async def test_file_store_read_seams_refuse_a_symlink_under_every_spelling() -> None:
    # The symlink dirents are named paths too, so the refusal has to survive an
    # alias: production resolves the spelling first and then refuses the link it
    # finds (#2432), rather than missing because the string differed.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_leaves.add("alias")

    with pytest.raises(InvalidFilePathError):
        await store.read_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="./alias",
        )
    with pytest.raises(InvalidFilePathError):
        async for _ in store.open_file_stream(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="./alias",
        ):
            pass


async def test_file_store_write_file_lands_on_the_file_a_spelling_names() -> None:
    # A write reaches the seeded entry rather than starting a second one beside it
    # under the caller's spelling -- production has one file there whichever
    # spelling arrives -- and the overwritten bytes are retained as a version, so
    # the retain-before-overwrite contract (FR-FILE-3) survives the aliasing too.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["./notes.txt"] = b"old"

    await store.write_file(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="notes.txt",
        content=b"new",
    )

    assert store.files == {"./notes.txt": b"new"}
    assert [
        version.version_id
        for version in await store.list_versions(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="./notes.txt",
        )
    ] == ["v1"]
    # The observation list records the argument as passed, unchanged by any of it.
    assert store.writes == [("notes.txt", b"new")]


@pytest.mark.parametrize("root", ["", ".", "./"])
async def test_file_store_write_file_refuses_the_root(root: str) -> None:
    # The root names a directory, not a file, and both backends refuse to write it
    # with ``PathTraversalError("rel_path must name a file, not the root")``
    # (``FsStorage._write_file``, ``ObjectStorage.write_file``, issue #542), which
    # ``StorageFileStoreAdapter.write_file`` surfaces as ``InvalidFilePathError``.
    # Every spelling here canonicalises to ``.``, so a fake that stored it held a
    # FILE named ``.`` -- the forgiving direction the sibling fake in ``fakes.py``
    # closed in #3093 (issue #3091).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()

    with pytest.raises(InvalidFilePathError):
        await store.write_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=root,
            content=b"x",
        )

    assert store.files == {}
    assert store.writes == []


async def test_file_store_retain_if_changed_answers_every_spelling() -> None:
    # The running-edit snapshot (#351) reads the authoritative copy through the
    # same rule, so an alias retains the seeded file instead of no-oping as a
    # missing one.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["./notes.txt"] = b"seeded"

    await store.retain_if_changed(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="notes.txt",
    )

    assert store.retained == [("notes.txt", b"seeded")]


async def test_file_store_delete_file_removes_what_a_spelling_names() -> None:
    # Both the seeded file and the seeded symlink dirent: production unlinks the
    # one entry every spelling resolves to (#2429), so neither can survive a
    # delete that reached it by an alias.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["./notes.txt"] = b"x"
    store.symlink_leaves.add("alias")

    await store.delete_file(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="notes.txt",
    )
    await store.delete_file(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="./alias",
    )

    assert store.files == {}
    assert store.symlink_leaves == set()
    assert store.deleted_files == ["notes.txt", "./alias"]


async def test_file_store_rename_file_moves_what_a_spelling_names() -> None:
    # The source resolves to the seeded entry and the destination is keyed as
    # production keys it, so a later read finds the file under the name it was
    # moved to rather than under the caller's spelling of it.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["./old.txt"] = b"payload"

    await store.rename_file(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="old.txt",
        to_path="./new.txt",
    )

    assert store.files == {"new.txt": b"payload"}


async def test_file_store_rename_file_refuses_a_bad_destination_before_a_miss() -> None:
    # The same gate order ``rename_dir`` pins, on the file seam: both ``RelPath``
    # constructions are arguments of one Storage call, so the destination is
    # refused ahead of the missing-source miss.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()

    with pytest.raises(InvalidFilePathError):
        await store.rename_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="ghost.txt",
            to_path="../escape",
        )


async def test_file_store_rename_file_lands_on_the_file_a_destination_names() -> None:
    # The real seam OVERWRITES an occupied file destination -- fs ``os.rename``
    # replaces the dirent and the object backend's copy replaces the key; the 409
    # is ``RenameFile``'s own never-clobber pre-check, not the seam's. So the move
    # lands on the one file the destination already names, the way ``write_file``
    # does, rather than beside it under the canonical spelling: that left two
    # spellings of one path in ``files``, and the next read blamed the seed for a
    # state the fake had made itself (issue #3071).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["old.txt"] = b"a"
    store.files["./taken.txt"] = b"b"

    await store.rename_file(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="old.txt",
        to_path="taken.txt",
    )

    assert store.files == {"./taken.txt": b"a"}


async def test_file_store_version_reads_answer_every_spelling() -> None:
    # The history and the retained bytes are keyed by path as well, and a test can
    # seed retained bytes with no history list, so both reads resolve the spelling
    # over what is actually seeded.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.versions["f"] = ["v1"]
    store.version_bytes[("f", "v1")] = b"old-content"

    assert [
        version.version_id
        for version in await store.list_versions(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="./f",
        )
    ] == ["v1"]
    assert (
        await store.read_version(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="./f",
            version_id="v1",
        )
        == b"old-content"
    )


async def test_file_store_retain_if_changed_dedups_across_spellings() -> None:
    # The history and its bytes are joined on the canonical path, not on the
    # spelling each is seeded under. Production keys the ring by ``rel_path.parts``
    # (``FsStorage._versions_dir``, ``ObjectStorage._versions_prefix``) and compares
    # the authoritative copy against the newest member of THAT ring
    # (``_matches_newest_version``), so unchanged bytes retain nothing. Joining the
    # raw spellings instead reads the newest version as absent and churns a
    # spurious second copy of identical bytes into the ring -- the exact churn the
    # dedup of #351 exists to prevent.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["f"] = b"same"
    store.versions["f"] = ["v1"]
    store.version_bytes[("./f", "v1")] = b"same"

    await store.retain_if_changed(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="f",
    )

    assert store.retained == []
    assert [
        version.version_id
        for version in await store.list_versions(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )
    ] == ["v1"]


async def test_file_store_version_reads_span_the_spellings_of_one_history() -> None:
    # Both backends address the ring by ``rel_path.parts``, so ``f`` and ``./f``
    # name the same directory / key prefix: every id in that ring is readable under
    # either spelling. Choosing one spelling first and then looking the id up inside
    # it reports the other version missing -- out of a set, and so differently from
    # run to run.
    #
    # The RING is seeded under one spelling, because that is all production can
    # hold (two ``versions`` keys for one path is refused, below). The retained
    # BYTES are cross-spelled, which production can hold: two ids, one ring.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.versions["f"] = ["v1", "v2"]
    store.version_bytes[("f", "v1")] = b"one"
    store.version_bytes[("./f", "v2")] = b"two"

    async def _read(rel_path: str, version_id: str) -> bytes:
        return await store.read_version(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=rel_path,
            version_id=version_id,
        )

    # Either spelling reaches either version, the cross-spelled pairs included.
    assert await _read("f", "v1") == b"one"
    assert await _read("./f", "v2") == b"two"
    assert await _read("f", "v2") == b"two"
    assert await _read("./f", "v1") == b"one"
    # And the listing answers an alias spelling with that ring. The order asserted
    # is the seeded list's own, not a merge of two seeds, so it holds however the
    # seeds are written.
    assert [
        version.version_id
        for version in await store.list_versions(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f//",
        )
    ] == ["v1", "v2"]


@pytest.mark.parametrize("spellings", [("f", "./f"), ("./f", "f")])
async def test_file_store_refuses_a_history_seeded_under_two_spellings(
    spellings: tuple[str, str],
) -> None:
    # A canonical path has ONE ring at the real seam, so two ``versions`` keys that
    # resolve to the same path are a state production cannot hold. Merging them
    # would have to invent an order -- ``["v1", "v2"]`` or ``["v2", "v1"]`` purely
    # by which spelling was typed first -- and a pin on either would be a pin on
    # nothing, so the fake reports the seeding mistake instead. Parametrized over
    # BOTH orders because the whole point is that neither is privileged.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    first, second = spellings
    store.versions[first] = ["v1"]
    store.versions[second] = ["v2"]

    with pytest.raises(AssertionError, match="ONE history"):
        await store.list_versions(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )


@pytest.mark.parametrize("spellings", [("f", "./f"), ("./f", "f")])
async def test_file_store_refuses_a_file_seeded_under_two_spellings(
    spellings: tuple[str, str],
) -> None:
    # The same refusal the history ring gets, for the same reason: a canonical
    # path names ONE file at the real seam, so two ``files`` keys that resolve to
    # it are a state production cannot hold. Resolving it by picking would answer
    # out of the dict's insertion order, and a read, a write, a delete and a
    # rename would each act on whichever spelling was typed first (issue #3032).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    first, second = spellings
    store.files[first] = b"one"
    store.files[second] = b"two"

    with pytest.raises(AssertionError, match="ONE file"):
        await store.read_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )


@pytest.mark.parametrize("spellings", [("world", "./world"), ("./world", "world")])
async def test_file_store_refuses_a_directory_seeded_under_two_spellings(
    spellings: tuple[str, str],
) -> None:
    # ``list_dir`` used to answer from a canonical-keyed VIEW of ``dirs``, which
    # drops one of two equivalent keys by insertion order rather than reporting
    # them -- the same pick in a different shape, and a listing is exactly where a
    # silently dropped seed reads as a product bug rather than a seeding one.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    first, second = spellings
    store.dirs[first] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)]
    store.dirs[second] = [
        FileEntry(name="session.lock", kind=FileEntryKind.FILE, size=1)
    ]

    with pytest.raises(AssertionError, match="ONE directory"):
        await store.list_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="world",
        )


@pytest.mark.parametrize("container", ["symlink_leaves", "symlink_loops"])
@pytest.mark.parametrize("spellings", [("alias", "./alias"), ("./alias", "alias")])
async def test_file_store_refuses_a_symlink_dirent_seeded_under_two_spellings(
    container: str, spellings: tuple[str, str]
) -> None:
    # One name carries ONE dirent, so two spellings of it in the link sets are the
    # same seeding mistake. The stakes are higher here than a wrong read: the
    # delete discards the spelling it resolved and the other survives, so a name
    # the caller deleted still answers ``path_exists``. These two containers are
    # SET-backed, so the surviving spelling was chosen by hash order -- the same
    # seed resolving differently from run to run, which is the flake-shaped
    # failure this refusal exists to make legible. The seed order is parametrized
    # alongside the dict-backed containers even though a set cannot record it,
    # because the point is that neither spelling is privileged anywhere.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    dirents: set[str] = getattr(store, container)
    for spelling in spellings:
        dirents.add(spelling)

    with pytest.raises(AssertionError, match="ONE dirent"):
        await store.delete_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="alias",
        )


@pytest.mark.parametrize(("leaf", "loop"), [("alias", "./alias"), ("./alias", "alias")])
async def test_file_store_refuses_a_symlink_dirent_seeded_across_both_link_sets(
    leaf: str, loop: str
) -> None:
    # ``delete_file`` resolves a dirent over the leaves/loops UNION, so one name
    # seeded as a leaf under one spelling and as a loop under another is the same
    # mistake as a duplicate inside either set: a name carries one dirent, and a
    # link is a loop or it is not. A guard per set misses it -- the delete then
    # discards one spelling and the other survives to answer ``path_exists``, with
    # every other test still green (issue #3071). This settles the union
    # ``delete_file`` searches, not a rule across every container (PR #3031).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_leaves.add(leaf)
    store.symlink_loops.add(loop)

    with pytest.raises(AssertionError, match="ONE dirent"):
        await store.delete_file(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="alias",
        )


@pytest.mark.parametrize("spellings", [("f", "./f"), ("./f", "f")])
async def test_file_store_refuses_one_version_id_seeded_under_two_spellings(
    spellings: tuple[str, str],
) -> None:
    # ``version_bytes`` is keyed by the COMPOUND id, so the refusal is too: two
    # ids under two spellings are two members of one ring and stay legal (pinned
    # above), while ONE id under two spellings is one version with two sets of
    # bytes -- which ``versions/<parts>/<id>`` cannot hold in either backend.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    first, second = spellings
    store.version_bytes[(first, "v1")] = b"one"
    store.version_bytes[(second, "v1")] = b"two"

    with pytest.raises(AssertionError, match="ONE retained version"):
        await store.read_version(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
            version_id="v1",
        )


async def test_file_store_rollback_restores_what_a_spelling_names() -> None:
    # Rollback restores through ``write_file``, so it has to find the retained
    # bytes under an alias and land them on the seeded file (#351 reversibility).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["f"] = b"current"
    store.version_bytes[("f", "v1")] = b"old-content"

    await store.rollback(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="./f",
        version_id="v1",
    )

    assert store.files["f"] == b"old-content"
    assert store.rollbacks == [("./f", "v1")]


async def test_file_store_make_dir_refuses_what_production_refuses() -> None:
    # ``make_dir`` records the call rather than creating anything, so the
    # ``RelPath`` the adapter builds is the whole of what there is to model here --
    # and without it an unusable path is recorded as a directory creation.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()

    with pytest.raises(InvalidFilePathError):
        await store.make_dir(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="../escape",
        )
    assert store.made_dirs == []


def _download_dir(
    store: FakeFileStore, community: uuid.UUID, server_id: uuid.UUID, rel_path: str
) -> AsyncIterator[bytes]:
    return store.download_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=rel_path,
    )


def _export_dir(
    store: FakeFileStore, community: uuid.UUID, server_id: uuid.UUID, rel_path: str
) -> AsyncIterator[bytes]:
    return store.export_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=rel_path,
        extra=[],
    )


# Both dir-zip streams are pinned by every case below because production builds
# them from ONE body: ``StorageFileStoreAdapter.download_dir`` and ``.export_dir``
# both return ``_download_dir_gen``, which differs only in the ``extra`` in-memory
# entries appended after the subtree. A rule that held for one and not the other
# would be a divergence the fake invented (issue #2976).
_DirZip = Callable[[FakeFileStore, uuid.UUID, uuid.UUID, str], AsyncIterator[bytes]]


@pytest.mark.parametrize("open_zip", [_download_dir, _export_dir])
async def test_file_store_dir_zip_on_an_unknown_directory_reports_not_found(
    open_zip: _DirZip,
) -> None:
    # The listing contract above, on the two methods that were left deciding
    # nothing about the path they were handed (issue #2976). The real gate IS a
    # listing: ``_download_dir_gen`` opens the pinned working-set view and calls
    # ``view.list_dir(_rel_path(rel_path))`` before the zip starts, translating
    # ``NotFoundError`` into ``ServerFileNotFoundError``. Both backends miss there
    # for a non-root path that lists nothing -- gone, or a plain file
    # (``_NOT_A_LISTABLE_DIR`` carries ENOTDIR for the fs view;
    # ``_ObjectWorkingSetView.list_dir`` guards its miss with ``and sub``) -- and
    # the Port states the view's miss set is exactly ``FileStore.list_dir``'s. So
    # a directory nothing seeded streamed ``b"zip-bytes"`` here where production
    # 404s: the forgiving direction, the same class as #2867, #2886 and #2887.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["world/level.dat"] = b"x"

    stream = open_zip(store, community, server_id, "nope")
    with pytest.raises(ServerFileNotFoundError):
        async for _ in stream:
            pass

    # A seeded file is not a directory to zip either, for the same reason.
    stream = open_zip(store, community, server_id, "world/level.dat")
    with pytest.raises(ServerFileNotFoundError):
        async for _ in stream:
            pass


@pytest.mark.parametrize("open_zip", [_download_dir, _export_dir])
async def test_file_store_dir_zip_refuses_a_requested_symlink(
    open_zip: _DirZip,
) -> None:
    # The refusal half of the same gate: the adapter's pre-walk listing translates
    # a refused REQUESTED path into ``InvalidFilePathError`` before a byte of zip
    # exists, and the walk's skip of a refused child must not soften it
    # (``test_download_dir_refuses_a_requested_root_that_escapes``, #2427). A
    # symlink at any component is refused by the real seam (#2432), the leaf and
    # the intermediate link alike (issue #3091).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_leaves.add("alias")
    store.symlink_through.add("alias/inner")

    for requested in ("alias", "alias/inner"):
        stream = open_zip(store, community, server_id, requested)
        with pytest.raises(InvalidFilePathError):
            async for _ in stream:
                pass


@pytest.mark.parametrize("root", ["", ".", "./"])
@pytest.mark.parametrize("open_zip", [_download_dir, _export_dir])
async def test_file_store_dir_zip_on_the_root_streams_rather_than_missing(
    open_zip: _DirZip, root: str
) -> None:
    # The other half of the contract, and load-bearing rather than theoretical:
    # ``ExportServer`` always passes ``rel_path="."``, so a refusal that swallowed
    # the root would make every export a 404. Both views answer the root without a
    # miss -- ``_FsWorkingSetView.list_dir`` and ``_ObjectWorkingSetView.list_dir``
    # each guard the unpinned miss with ``if not rel_path.parts``, and the object
    # backend's pinned miss with ``and sub`` -- for EVERY spelling ``RelPath``
    # normalises to empty ``parts``.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()

    stream = open_zip(store, community, server_id, root)
    assert [chunk async for chunk in stream] != []


@pytest.mark.parametrize("alias", ["world", "world/", "./world", "world//"])
@pytest.mark.parametrize("open_zip", [_download_dir, _export_dir])
async def test_file_store_dir_zip_answers_every_spelling_of_a_directory(
    open_zip: _DirZip, alias: str
) -> None:
    # One path rule, not a third one (issue #2975): the adapter builds a
    # ``RelPath`` here exactly as it does for the listing, so all four spellings
    # reach the backends as ``world`` and zip it. Deciding on the raw string
    # instead 404s three of them -- a directory that LISTS and DELETES under a
    # spelling but cannot be downloaded under it.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)]

    stream = open_zip(store, community, server_id, alias)
    assert [chunk async for chunk in stream] != []


def _zip_infos(blob: bytes) -> list[tuple[str, bytes, int]]:
    # Members rather than bytes: each entry carries its write time, so two archives
    # of one subtree differ byte-for-byte across a clock second.
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        return [
            (info.filename, zf.read(info), info.compress_type) for info in zf.infolist()
        ]


@pytest.mark.parametrize("open_zip", [_download_dir, _export_dir])
async def test_file_store_dir_zip_streams_the_subtree_as_production_walks_it(
    open_zip: _DirZip,
) -> None:
    # ``download_dir`` streamed the placeholder ``b"zip-bytes"`` for any directory
    # that exists and ``export_dir`` zipped EVERY seeded file whatever ``rel_path``
    # named, so a use case that downloads or exports a subdirectory and asserts on
    # the archive passed here against an archive production never writes -- the
    # class #3034 / #3069 closed in ``fakes.py`` (issue #3091). Production builds
    # both streams from ``_download_dir_gen``, so the archive is pinned on both,
    # member for member, as ``StorageFileStoreAdapter`` writes it:
    #
    # - arcnames relative to ``rel_path``, and only what sits under it
    #   (``test_download_dir_streams_zip_of_subtree`` pins it against live fs);
    # - in ``_walk_files``' order over the listings: each level's files are zipped
    #   as met and its subdirectories pushed onto a stack, so they are descended
    #   after the files and in REVERSE listing order. Each level is seeded
    #   name-sorted, as both backends list it, with files and directories
    #   interleaved, so neither a path sort nor an in-order recursion reproduces it;
    # - files only: a directory contributes no entry, an empty one nothing at all;
    # - deflated (``compression=zipfile.ZIP_DEFLATED``).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["."] = [
        FileEntry(name="a", kind=FileEntryKind.DIRECTORY, size=0),
        FileEntry(name="z.txt", kind=FileEntryKind.FILE, size=7),
    ]
    store.dirs["a"] = [
        FileEntry(name="b.txt", kind=FileEntryKind.FILE, size=1),
        FileEntry(name="empty", kind=FileEntryKind.DIRECTORY, size=0),
        FileEntry(name="sub", kind=FileEntryKind.DIRECTORY, size=0),
        FileEntry(name="sub2", kind=FileEntryKind.DIRECTORY, size=0),
        FileEntry(name="y.txt", kind=FileEntryKind.FILE, size=1),
    ]
    store.dirs["a/empty"] = []
    store.dirs["a/sub"] = [FileEntry(name="w.txt", kind=FileEntryKind.FILE, size=1)]
    store.dirs["a/sub2"] = [FileEntry(name="v.txt", kind=FileEntryKind.FILE, size=1)]
    store.files["a/b.txt"] = b"b"
    store.files["a/y.txt"] = b"y"
    store.files["a/sub/w.txt"] = b"w"
    store.files["a/sub2/v.txt"] = b"v"
    store.files["z.txt"] = b"outside"

    stream = open_zip(store, community, server_id, "a")
    blob = b"".join([chunk async for chunk in stream])

    assert _zip_infos(blob) == [
        ("b.txt", b"b", zipfile.ZIP_DEFLATED),
        ("y.txt", b"y", zipfile.ZIP_DEFLATED),
        ("sub2/v.txt", b"v", zipfile.ZIP_DEFLATED),
        ("sub/w.txt", b"w", zipfile.ZIP_DEFLATED),
    ]


@pytest.mark.parametrize("open_zip", [_download_dir, _export_dir])
async def test_file_store_dir_zip_skips_a_listed_file_nothing_holds(
    open_zip: _DirZip,
) -> None:
    # A listing describes every dirent, including ones no read will serve -- a
    # dangling symlink is listed but its read refused, a member deleted after the
    # listing is a miss -- and ``_download_dir_gen`` SKIPS such a member rather
    # than aborting the zip (``test_download_dir_skips_a_member_it_cannot_read``).
    # This fake seeds a listing apart from the bytes (a listing alone is what a
    # size lookup needs), so a listed name nothing in ``files`` holds is that
    # unreadable member.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [
        FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=5),
        FileEntry(name="session.lock", kind=FileEntryKind.FILE, size=1),
    ]
    store.files["world/level.dat"] = b"level"

    stream = open_zip(store, community, server_id, "world")
    blob = b"".join([chunk async for chunk in stream])

    assert _zip_infos(blob) == [("level.dat", b"level", zipfile.ZIP_DEFLATED)]


async def test_file_store_export_dir_appends_extra_after_the_subtree() -> None:
    # ``extra`` is the one thing ``export_dir`` adds to ``download_dir``: the
    # adapter writes the in-memory entries AFTER the subtree's files
    # (``test_export_dir_appends_extra_entries``), under their own arcnames.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=5)]
    store.files["world/level.dat"] = b"level"

    stream = store.export_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world",
        extra=[("export_metadata.json", b'{"format": 1}')],
    )
    blob = b"".join([chunk async for chunk in stream])

    assert _zip_infos(blob) == [
        ("level.dat", b"level", zipfile.ZIP_DEFLATED),
        ("export_metadata.json", b'{"format": 1}', zipfile.ZIP_DEFLATED),
    ]


# --- read: state branching -------------------------------------------------


async def test_read_at_rest_reads_storage() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    store.files["server.properties"] = b"motd=hi"
    cp = FakeControlPlane()
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=store)

    out = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
    )
    assert out == b"motd=hi"
    assert cp.dispatched == []  # never touched the worker


async def test_read_running_reads_control_plane() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.OK, file_content=b"live-bytes")
    )
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=store)

    out = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
    )
    assert out == b"live-bytes"
    assert [d[0] for d in cp.dispatched] == ["read_file"]


async def test_read_running_disconnected_worker_raises_unavailable() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(raise_unavailable=True)
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=FakeFileStore())

    with pytest.raises(WorkerUnavailableError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
        )


async def test_read_transitional_state_is_unsettled() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STARTING,
            worker=worker,
        ),
    )
    use_case = ReadFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=FakeFileStore()
    )
    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )


async def test_read_unknown_observed_is_at_rest() -> None:
    # desired=stopped + observed=unknown (worker gone) still counts at rest.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.UNKNOWN,
        ),
    )
    store = FakeFileStore()
    store.files["f"] = b"x"
    use_case = ReadFile(uow=uow, control_plane=FakeControlPlane(), file_store=store)
    assert (
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )
        == b"x"
    )


async def test_crashed_observed_is_at_rest_for_read_write_and_list() -> None:
    # desired=stopped + observed=crashed (the EULA-crash case, issue #197): a
    # crashed process has no live working set, so file ops branch to Storage
    # instead of 409 server_unsettled. Covers read, write, and list in one place.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.CRASHED,
        ),
    )
    store = FakeFileStore()
    store.files["eula.txt"] = b"eula=false"
    store.dirs[""] = [FileEntry(name="eula.txt", kind=FileEntryKind.FILE, size=10)]
    cp = FakeControlPlane()

    read_out = await ReadFile(uow=uow, control_plane=cp, file_store=store)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="eula.txt",
    )
    assert read_out == b"eula=false"

    await WriteFile(uow=uow, control_plane=cp, file_store=store)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="eula.txt",
        content=b"eula=true",
    )
    assert store.files["eula.txt"] == b"eula=true"

    listing = await ListDir(uow=uow, control_plane=cp, file_store=store)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="",
    )
    assert [e.name for e in listing.entries] == ["eula.txt"]
    assert cp.dispatched == []  # never touched the worker


async def test_read_missing_server_is_not_found() -> None:
    uow = FakeUnitOfWork()
    use_case = ReadFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=FakeFileStore()
    )
    with pytest.raises(ServerNotFoundError):
        await use_case(
            community_id=CommunityId(uuid.uuid4()),
            server_id=ServerId(uuid.uuid4()),
            rel_path="f",
        )


async def test_read_running_file_access_denied_maps_to_invalid_path() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.FILE_ACCESS_DENIED, message="nope")
    )
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=FakeFileStore())
    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="../escape",
        )
    # An unspecified reason (the genuine path denial) keeps the invalid_path reason.
    assert caught.value.reason == "invalid_path"


def _running_read(
    community: uuid.UUID, server_id: uuid.UUID, outcome: CommandOutcome
) -> ReadFile:
    """A ReadFile use case over a running server returning ``outcome`` (issue #548)."""

    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=uuid.uuid4(),
        ),
    )
    cp = FakeControlPlane(outcome=outcome)
    return ReadFile(uow=uow, control_plane=cp, file_store=FakeFileStore())


async def test_read_running_is_a_directory_maps_to_is_a_directory_reason() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = _running_read(
        community,
        server_id,
        CommandOutcome(
            status=CommandStatus.FILE_ACCESS_DENIED,
            file_access_reason=FileAccessReason.IS_A_DIRECTORY,
        ),
    )
    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="config",
        )
    assert caught.value.reason == "is_a_directory"


async def test_read_running_symlink_refused_maps_to_symlink_reason() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = _running_read(
        community,
        server_id,
        CommandOutcome(
            status=CommandStatus.FILE_ACCESS_DENIED,
            file_access_reason=FileAccessReason.SYMLINK_REFUSED,
        ),
    )
    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="link",
        )
    assert caught.value.reason == "symlink_refused"


async def test_read_running_payload_too_large_maps_to_file_too_large() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = _running_read(
        community,
        server_id,
        CommandOutcome(
            status=CommandStatus.FILE_ACCESS_DENIED,
            file_access_reason=FileAccessReason.PAYLOAD_TOO_LARGE,
        ),
    )
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="big.bin",
        )


async def test_read_running_traversal_rejected_before_dispatch() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane()
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=FakeFileStore())
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="../escape",
        )
    assert cp.dispatched == []  # rejected at the edge; never reached the worker


async def test_read_running_server_not_found_maps_to_file_not_found() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(outcome=CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND))
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=FakeFileStore())
    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="gone",
        )


async def test_read_running_internal_failure_maps_to_dispatch_error() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(outcome=CommandOutcome(status=CommandStatus.INTERNAL))
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=FakeFileStore())
    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )


async def test_read_running_failure_logs_warning_with_server_and_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An unmapped Worker file-command failure turns into a CommandDispatchError;
    # the Worker's message is logged at WARN with server_id and command kind
    # context so the failure is diagnosable, while the raw message stays out of
    # the HTTP body (issue #200).
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.INTERNAL, message="disk error")
    )
    use_case = ReadFile(uow=uow, control_plane=cp, file_store=FakeFileStore())

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(CommandDispatchError),
    ):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )

    record = next(r for r in caplog.records if r.levelno == logging.WARNING)
    message = record.getMessage()
    assert "disk error" in message
    assert "ReadFile" in message
    assert str(server_id) in message


# --- write: state branching + cap ------------------------------------------


async def test_write_at_rest_writes_storage() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    cp = FakeControlPlane()
    use_case = WriteFile(uow=uow, control_plane=cp, file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
        content=b"[]",
    )
    assert store.writes == [("ops.json", b"[]")]
    assert cp.dispatched == []


# --- write: platform-managed server.properties keys (issue #2623) -----------


def _props_writer(
    *,
    community: uuid.UUID,
    server_id: uuid.UUID,
    current: bytes | None,
    running_worker: uuid.UUID | None = None,
    game_port: int | None = None,
) -> tuple[WriteFile, FakeFileStore, FakeControlPlane]:
    """A WriteFile over a server whose server.properties holds *current*."""

    uow = FakeUnitOfWork()
    server = _server(
        community_id=community,
        server_id=server_id,
        desired=(DesiredState.RUNNING if running_worker else DesiredState.STOPPED),
        observed=(ObservedState.RUNNING if running_worker else ObservedState.STOPPED),
        worker=running_worker,
    )
    server.game_port = game_port
    _seed(uow, server)
    store = FakeFileStore()
    if current is not None:
        store.files["server.properties"] = current
    cp = FakeControlPlane()
    return WriteFile(uow=uow, control_plane=cp, file_store=store), store, cp


_CURRENT_PROPS = (
    b"server-port=25565\nenable-rcon=true\nrcon.port=25575\n"
    b"rcon.password=tok\nmotd=hi\n"
)


async def test_write_properties_changing_platform_key_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=_CURRENT_PROPS
    )
    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=_CURRENT_PROPS.replace(b"server-port=25565", b"server-port=25999"),
        )
    assert excinfo.value.key == "server-port"
    assert store.writes == []


async def test_write_properties_leaving_platform_keys_alone_is_allowed() -> None:
    # Editing a user key in the same file is exactly what the file browser is
    # for; only the platform-owned values are off limits.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=_CURRENT_PROPS
    )
    incoming = _CURRENT_PROPS.replace(b"motd=hi", b"motd=bye")
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
        content=incoming,
    )
    assert store.writes == [("server.properties", incoming)]


@pytest.mark.parametrize(
    ("game_port", "refused"),
    [
        pytest.param(25565, None, id="a server with a port"),
        pytest.param(None, "enable-rcon", id="a server without one"),
    ],
)
async def test_write_properties_compares_the_start_the_server_gets(
    game_port: int | None, refused: str | None
) -> None:
    # Java 7, 8 and 11 throw on the colour code a digit short, so a server up
    # to Minecraft 1.13.2 reads nothing from that line on. A start of a server
    # with a port writes the port and RCON lines before it (issue #5050); one
    # without a port starts without them.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    current = b"motd=hi\n" + _CURRENT_PROPS.replace(b"motd=hi\n", b"")
    use_case, store, _ = _props_writer(
        community=community,
        server_id=server_id,
        current=current,
        game_port=game_port,
    )
    incoming = current.replace(b"motd=hi", rb"motd=\uA7aWelcome")
    write = use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
        content=incoming,
    )
    if refused is None:
        await write
        assert store.writes == [("server.properties", incoming)]
    else:
        with pytest.raises(PlatformManagedKeyError) as excinfo:
            await write
        assert excinfo.value.key == refused
        assert store.writes == []


@pytest.mark.parametrize(
    ("past", "refused"),
    [(0, False), (1, True)],
    ids=["a_start_leaves_it_at_4_mib", "a_start_takes_it_a_byte_past_4_mib"],
)
async def test_write_properties_a_start_would_take_past_4_mib_is_too_large(
    past: int, refused: bool
) -> None:
    # The edit is at most 4 MiB, but each start of a server with a port writes
    # its port and RCON lines, 109 bytes on port 25565, both before and after
    # the file's other lines (issues #4769, #5050). A file that already holds
    # those lines grows by 109 bytes. One that start would take past the 4 MiB
    # the Worker reads is refused, as one past 4 MiB is, and the file stays as
    # it was (#5125).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community,
        server_id=server_id,
        current=_CURRENT_PROPS,
        game_port=25565,
    )
    keys = _CURRENT_PROPS.replace(b"rcon.password=tok", b"rcon.password=" + b"p" * 43)
    size = MAX_EDIT_BYTES - 109 + past
    incoming = keys + b"#" * (size - len(keys) - 1) + b"\n"

    async def _write() -> None:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=incoming,
        )

    if refused:
        with pytest.raises(FileTooLargeError):
            await _write()
        assert store.files == {"server.properties": _CURRENT_PROPS}
        assert store.writes == []
    else:
        await _write()
        assert store.writes == [("server.properties", incoming)]


async def test_write_properties_dropping_rcon_port_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=_CURRENT_PROPS
    )
    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=_CURRENT_PROPS.replace(b"rcon.port=25575\n", b""),
        )
    assert excinfo.value.key == "rcon.port"
    assert store.writes == []


async def test_write_properties_appending_duplicate_platform_key_is_refused() -> None:
    # Java's Properties.load is last-occurrence-wins, so an appended second line
    # changes what the server reads even though the original line is untouched.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=_CURRENT_PROPS
    )
    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=_CURRENT_PROPS + b"rcon.port:6379\n",
        )
    assert excinfo.value.key == "rcon.port"
    assert store.writes == []


async def test_write_properties_adding_platform_key_to_legacy_file_is_refused() -> None:
    # A file with no rcon line must not gain one through the files API: that is
    # the platform's key to set, not the user's.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=b"motd=hi\n"
    )
    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=b"motd=hi\nenable-rcon=true\n",
        )
    assert excinfo.value.key == "enable-rcon"
    assert store.writes == []


async def test_write_properties_when_absent_refuses_platform_keys() -> None:
    # No authoritative file yet: an incoming platform key has nothing to match,
    # so it is an addition and refused.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=None
    )
    with pytest.raises(PlatformManagedKeyError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=b"server-port=25565\n",
        )
    assert store.writes == []


async def test_write_properties_when_absent_allows_user_keys() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=None
    )
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
        content=b"motd=hi\n",
    )
    assert store.writes == [("server.properties", b"motd=hi\n")]


async def test_write_properties_guard_is_root_level_only() -> None:
    # A same-named file elsewhere in the tree is not the file the server reads.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=_CURRENT_PROPS
    )
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="backups/server.properties",
        content=b"server-port=25999\n",
    )
    assert store.writes == [("backups/server.properties", b"server-port=25999\n")]


async def test_write_unrelated_file_is_unaffected_by_the_guard() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=_CURRENT_PROPS
    )
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
        content=b"[]",
    )
    assert store.writes == [("ops.json", b"[]")]


# What Minecraft's boot rewrite leaves in the LIVE working set: the keys the
# seeded file omits are filled in with defaults, so the live copy legitimately
# carries platform-managed keys the authoritative copy does not (issue #2623
# review). The editor reads and writes THIS copy while the server runs.
_LIVE_PROPS = _CURRENT_PROPS + (
    b"resource-pack=\nresource-pack-sha1=\nrequire-resource-pack=false\n"
    b"resource-pack-prompt=\n"
)


def _running_props_writer(
    *, community: uuid.UUID, server_id: uuid.UUID, authoritative: bytes, live: bytes
) -> tuple[WriteFile, FakeFileStore, FakeControlPlane]:
    """A running-server WriteFile whose live set and Storage copy differ."""

    use_case, store, _ = _props_writer(
        community=community,
        server_id=server_id,
        current=authoritative,
        running_worker=uuid.uuid4(),
    )
    cp = FakeControlPlane(
        outcomes={
            "read_file": CommandOutcome(status=CommandStatus.OK, file_content=live)
        }
    )
    return replace(use_case, control_plane=cp), store, cp


async def test_write_properties_while_running_compares_against_the_live_set() -> None:
    # The authoritative copy is the CreateServer seed; the live set is what
    # Minecraft rewrote on boot. A motd-only edit of the text the editor actually
    # showed must go through — comparing it against the stale authoritative copy
    # would refuse it, naming a resource-pack key the user never touched.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, _, cp = _running_props_writer(
        community=community,
        server_id=server_id,
        authoritative=_CURRENT_PROPS,
        live=_LIVE_PROPS,
    )
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
        content=_LIVE_PROPS.replace(b"motd=hi", b"motd=bye"),
    )
    assert [d[0] for d in cp.dispatched] == ["read_file", "edit_file"]


async def test_write_properties_while_running_is_refused_before_dispatch() -> None:
    # The running branch edits the live working set, which the stop-time snapshot
    # then publishes as the authoritative copy — so an unguarded running edit
    # reaches the same file by a slower route. The baseline is the live set.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case, store, cp = _running_props_writer(
        community=community,
        server_id=server_id,
        authoritative=_CURRENT_PROPS,
        live=_LIVE_PROPS,
    )
    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=_LIVE_PROPS.replace(b"rcon.password=tok", b"rcon.password=evil"),
        )
    assert excinfo.value.key == "rcon.password"
    assert [d[0] for d in cp.dispatched] == ["read_file"]
    assert store.retained == []


async def test_write_properties_on_a_crashed_server_stays_unsettled() -> None:
    # Neither resting target is well-defined on a crashed server, so the 409
    # answers first — the platform-key guard never runs and no baseline is read.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
        ),
    )
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = WriteFile(uow=uow, control_plane=FakeControlPlane(), file_store=store)
    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            content=_CURRENT_PROPS.replace(b"server-port=25565", b"server-port=25999"),
        )


async def test_write_properties_non_utf8_content_is_not_a_server_error() -> None:
    # A latin-1 motd is ordinary content; the guard must compare it, not 500 on it.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    current = _CURRENT_PROPS + b"motd=caf\xe9\n"
    use_case, store, _ = _props_writer(
        community=community, server_id=server_id, current=current
    )
    incoming = current.replace(b"motd=caf\xe9", b"motd=caf\xe9 bar")
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
        content=incoming,
    )
    assert store.writes == [("server.properties", incoming)]


async def test_write_running_edits_control_plane() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()
    store.files["ops.json"] = b"[]-seed"  # the at-rest authoritative copy
    cp = FakeControlPlane()
    use_case = WriteFile(uow=uow, control_plane=cp, file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
        content=b"[]",
    )
    assert [d[0] for d in cp.dispatched] == ["edit_file"]
    # The pre-edit authoritative bytes are snapshotted (retained as a version) so
    # a version is retained before the worker overwrites the live working set; the
    # authoritative current/ content is otherwise unchanged (FR-FILE-3, #344). The
    # snapshot rides retain_if_changed, not write_file, so current/ is never
    # re-written (#351).
    assert store.retained == [("ops.json", b"[]-seed")]
    assert store.writes == []
    assert store.files["ops.json"] == b"[]-seed"


async def test_write_running_versions_prior_authoritative_content() -> None:
    # Regression for #344: a running edit must retain the pre-edit authoritative
    # content as a version, so history is non-empty and rollback (once at rest)
    # restores it — just like an at-rest edit does.
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()
    store.files["ops.json"] = b"rcon=old"  # the at-rest seed
    cp = FakeControlPlane()

    await WriteFile(uow=uow, control_plane=cp, file_store=store)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
        content=b"rcon=new",
    )

    # The edit was dispatched to the worker (the live working set), not written to
    # current/ — the authoritative copy stays the pre-edit content for now.
    assert [d[0] for d in cp.dispatched] == ["edit_file"]
    assert store.files["ops.json"] == b"rcon=old"

    # A version of the pre-edit content is now retained (history is non-empty),
    # and rolling back to it once at rest restores the prior bytes.
    versions = await ListFileVersions(uow=uow, file_store=store, users=_NO_USERS)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
    )
    assert versions
    uow.servers.by_id[ServerId(server_id)].desired_state = DesiredState.STOPPED
    uow.servers.by_id[ServerId(server_id)].observed_state = ObservedState.STOPPED
    # The stop released the server once its final snapshot settled (issue #3998).
    uow.servers.by_id[ServerId(server_id)].assigned_worker_id = None
    await RollbackFile(uow=uow, file_store=store)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
        version_id=versions[0].version.version_id,
    )
    assert store.files["ops.json"] == b"rcon=old"


async def test_write_running_repeated_edits_retain_one_authoritative_version() -> None:
    # Regression for #351: N running edits to the same file all snapshot the SAME
    # frozen authoritative bytes (current/ stays put until the next stop-snapshot),
    # so the dedup must retain exactly ONE version, not N — otherwise repeated edits
    # would evict distinct at-rest versions from the bounded ring.
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()
    store.files["ops.json"] = b"rcon=old"  # the frozen at-rest seed
    cp = FakeControlPlane()
    use_case = WriteFile(uow=uow, control_plane=cp, file_store=store)

    for i in range(15):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="ops.json",
            content=f"rcon=new-{i}".encode(),
        )

    # Every edit dispatched to the worker, but only the FIRST snapshot retained a
    # version — the rest were deduped against it.
    assert [d[0] for d in cp.dispatched] == ["edit_file"] * 15
    assert store.retained == [("ops.json", b"rcon=old")]
    versions = await ListFileVersions(uow=uow, file_store=store, users=_NO_USERS)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
    )
    assert len(versions) == 1


async def test_write_running_absent_authoritative_file_skips_snapshot() -> None:
    # A file created while running has no authoritative copy to snapshot, so the
    # edit must not fail trying to version nothing (#344).
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()  # no seeded ops.json
    cp = FakeControlPlane()

    await WriteFile(uow=uow, control_plane=cp, file_store=store)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="ops.json",
        content=b"rcon=new",
    )

    assert [d[0] for d in cp.dispatched] == ["edit_file"]
    assert store.retained == []  # nothing to snapshot, no version churned
    assert store.writes == []


async def test_write_running_new_file_creates_through_to_working_set() -> None:
    # Regression for #544: creating a *new* file on a RUNNING server (a valid
    # relative path with no authoritative copy yet) is create-through to the live
    # working set — it dispatches edit_file and succeeds, NOT a misleading
    # invalid_path rejection. invalid_path (InvalidFilePathError) is reserved for a
    # genuinely malformed / traversal path, never "this file does not exist yet".
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()  # no authoritative copy of the new file
    cp = FakeControlPlane()  # the worker creates the file and reports OK

    await WriteFile(uow=uow, control_plane=cp, file_store=store)(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="pentest_running.txt",
        content=b"hello",
    )

    assert [d[0] for d in cp.dispatched] == ["edit_file"]


async def test_write_over_cap_is_rejected_before_dispatch() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    use_case = WriteFile(uow=uow, control_plane=FakeControlPlane(), file_store=store)
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="big",
            content=b"x" * (MAX_EDIT_BYTES + 1),
        )
    assert store.writes == []  # never reached the store


async def test_write_running_traversal_rejected_before_dispatch() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane()
    use_case = WriteFile(uow=uow, control_plane=cp, file_store=FakeFileStore())
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="../escape",
            content=b"x",
        )
    assert cp.dispatched == []  # rejected at the edge; never reached the worker


def _running_write(
    community: uuid.UUID, server_id: uuid.UUID, outcome: CommandOutcome
) -> WriteFile:
    """A WriteFile use case over a running server returning ``outcome`` (issue #548)."""

    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=uuid.uuid4(),
        ),
    )
    cp = FakeControlPlane(outcome=outcome)
    return WriteFile(uow=uow, control_plane=cp, file_store=FakeFileStore())


async def test_write_running_is_a_directory_maps_to_is_a_directory_reason() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = _running_write(
        community,
        server_id,
        CommandOutcome(
            status=CommandStatus.FILE_ACCESS_DENIED,
            file_access_reason=FileAccessReason.IS_A_DIRECTORY,
        ),
    )
    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="config",
            content=b"x",
        )
    assert caught.value.reason == "is_a_directory"


async def test_write_running_symlink_refused_maps_to_symlink_reason() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = _running_write(
        community,
        server_id,
        CommandOutcome(
            status=CommandStatus.FILE_ACCESS_DENIED,
            file_access_reason=FileAccessReason.SYMLINK_REFUSED,
        ),
    )
    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="link",
            content=b"x",
        )
    assert caught.value.reason == "symlink_refused"


async def test_write_running_payload_too_large_maps_to_file_too_large() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = _running_write(
        community,
        server_id,
        CommandOutcome(
            status=CommandStatus.FILE_ACCESS_DENIED,
            file_access_reason=FileAccessReason.PAYLOAD_TOO_LARGE,
        ),
    )
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="big.bin",
            content=b"x",
        )


async def test_write_transitional_state_is_unsettled() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPING,
            worker=worker,
        ),
    )
    use_case = WriteFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=FakeFileStore()
    )
    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
            content=b"x",
        )


# --- list / history / rollback ---------------------------------------------


async def test_list_dir_at_rest_reads_storage() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    store.dirs["."] = [FileEntry(name="world", kind=FileEntryKind.DIRECTORY, size=0)]
    cp = FakeControlPlane()
    use_case = ListDir(uow=uow, control_plane=cp, file_store=store)
    listing = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=".",
    )
    assert [e.name for e in listing.entries] == ["world"]
    assert listing.truncated is False  # the at-rest path is never truncated
    assert cp.dispatched == []  # never touched the worker


async def test_list_dir_running_reads_control_plane() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()
    # Storage is stale (empty); the live listing must come from the worker.
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=CommandStatus.OK,
            listing=OutcomeFileListing(
                entries=(
                    OutcomeFileEntry(
                        name="server.properties", kind=FileEntryKind.FILE, size=42
                    ),
                    OutcomeFileEntry(
                        name="world", kind=FileEntryKind.DIRECTORY, size=0
                    ),
                    OutcomeFileEntry(name="link", kind=FileEntryKind.SYMLINK, size=6),
                    OutcomeFileEntry(name="fifo", kind=FileEntryKind.OTHER, size=0),
                ),
                truncated=False,
            ),
        )
    )
    use_case = ListDir(uow=uow, control_plane=cp, file_store=store)

    listing = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=".",
    )
    assert [(e.name, e.kind, e.size) for e in listing.entries] == [
        ("server.properties", FileEntryKind.FILE, 42),
        ("world", FileEntryKind.DIRECTORY, 0),
        ("link", FileEntryKind.SYMLINK, 6),
        ("fifo", FileEntryKind.OTHER, 0),
    ]
    assert listing.truncated is False
    assert [d[0] for d in cp.dispatched] == ["list_files"]


class _RecordsListedPath(FakeControlPlane):
    """A control plane that records the path each ``list_files`` is sent."""

    def __init__(self, *, outcome: CommandOutcome) -> None:
        super().__init__(outcome=outcome)
        self.listed_paths: list[str] = []

    async def list_files(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        self.listed_paths.append(rel_path)
        return await super().list_files(
            worker_id=worker_id, server_id=server_id, rel_path=rel_path
        )


@pytest.mark.parametrize("root", ["./", ".//", "./."])
async def test_list_dir_running_sends_the_root_as_the_worker_spells_it(
    root: str,
) -> None:
    """A root spelling the store accepts lists the root while running too (#4741).

    The Worker lists the working-set root only as ``.`` or ``""``, so the running
    branch sends the path the store resolves, not the caller's spelling of it.
    """

    community, at_rest_id, running_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=at_rest_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=running_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=uuid.uuid4(),
        ),
    )
    store = FakeFileStore()
    store.dirs["."] = [FileEntry(name="world", kind=FileEntryKind.DIRECTORY, size=0)]
    cp = _RecordsListedPath(
        outcome=CommandOutcome(
            status=CommandStatus.OK,
            listing=OutcomeFileListing(
                entries=(
                    OutcomeFileEntry(
                        name="world", kind=FileEntryKind.DIRECTORY, size=0
                    ),
                ),
                truncated=False,
            ),
        )
    )
    use_case = ListDir(uow=uow, control_plane=cp, file_store=store)

    at_rest = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(at_rest_id),
        rel_path=root,
    )
    running = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(running_id),
        rel_path=root,
    )

    assert cp.listed_paths == ["."]
    assert running == at_rest


async def test_list_dir_running_passes_truncated_flag_through() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=CommandStatus.OK,
            listing=OutcomeFileListing(
                entries=(
                    OutcomeFileEntry(
                        name="world", kind=FileEntryKind.DIRECTORY, size=0
                    ),
                ),
                truncated=True,
            ),
        )
    )
    use_case = ListDir(uow=uow, control_plane=cp, file_store=FakeFileStore())

    listing = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=".",
    )
    assert [e.name for e in listing.entries] == ["world"]
    assert listing.truncated is True


class _ListsAWorkingDir(FakeControlPlane):
    """A Worker that lists a real working dir as its raw directory read does."""

    def __init__(self, working_dir: Path) -> None:
        super().__init__()
        self.working_dir = working_dir

    async def list_files(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        entries = tuple(
            OutcomeFileEntry(
                name=child.name,
                kind=FileEntryKind.DIRECTORY if child.is_dir() else FileEntryKind.FILE,
                size=0 if child.is_dir() else child.stat().st_size,
            )
            for child in (self.working_dir / rel_path).iterdir()
        )
        return CommandOutcome(
            status=CommandStatus.OK,
            listing=OutcomeFileListing(entries=entries, truncated=False),
        )


async def test_list_dir_running_lists_a_made_folder_as_at_rest(
    tmp_path: Path,
) -> None:
    """A running listing holds the names the at-rest listing holds.

    On the object store a folder made through the files API is kept as a
    ``.dir`` marker, which the hydrate carries to the Worker as a file. The
    Worker's working dir here is that hydrate unpacked, with the generation
    marker the Worker stamps at its root and a temp a crashed stamp leaves there.
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    cid, sid = CommunityId(community), ServerId(server_id)
    stored = (StorageCommunityId(community), StorageServerId(server_id))
    storage = build_harness("object", tmp_path).storage
    handle = await storage.begin_snapshot(*stored)
    await storage.write_snapshot(handle, tar_stream({"eula.txt": b"eula=true\n"}))
    await storage.commit_snapshot(handle)
    store = StorageFileStoreAdapter(storage=storage)
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    await MakeDir(uow=uow, file_store=store)(
        community_id=cid, server_id=sid, rel_path="folder"
    )
    await WriteFile(uow=uow, control_plane=FakeControlPlane(), file_store=store)(
        community_id=cid,
        server_id=sid,
        rel_path="folder/random.bin",
        content=b"\x00" * 16,
    )
    working_dir = tmp_path / "working"
    hydrate = await drain(storage.open_hydrate_source(*stored))
    with tarfile.open(fileobj=io.BytesIO(hydrate)) as tar:
        tar.extractall(working_dir, filter="data")
    (working_dir / ".mcsd_generation").write_bytes(b"2\n")
    (working_dir / ".mcsd_generation-1k2j").write_bytes(b"")
    list_dir = ListDir(
        uow=uow, control_plane=_ListsAWorkingDir(working_dir), file_store=store
    )

    async def names() -> dict[str, list[str]]:
        return {
            path: sorted(
                e.name
                for e in (
                    await list_dir(community_id=cid, server_id=sid, rel_path=path)
                ).entries
            )
            for path in (".", "folder")
        }

    at_rest = await names()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=uuid.uuid4(),
        ),
    )

    assert at_rest == {".": ["eula.txt", "folder"], "folder": ["random.bin"]}
    assert await names() == at_rest


async def test_list_dir_at_rest_on_fs_lists_a_dir_file_as_running(
    tmp_path: Path,
) -> None:
    """On fs a stopped server's listing holds the names a running one holds.

    A ``.dir`` file reaches an fs store by a snapshot of what the server wrote,
    by an import, or by a restore of an object-store backup, which holds the
    object store's folder markers. A directory named ``.dir`` is no marker.
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    cid, sid = CommunityId(community), ServerId(server_id)
    stored = (StorageCommunityId(community), StorageServerId(server_id))
    (tmp_path / "store").mkdir()
    storage = build_harness("fs", tmp_path / "store").storage
    handle = await storage.begin_snapshot(*stored)
    await storage.write_snapshot(
        handle,
        tar_stream(
            {
                "folder/.dir": b"",
                "folder/random.bin": b"\x00" * 16,
                "other/.dir/level.dat": b"level",
            }
        ),
    )
    await storage.commit_snapshot(handle)
    store = StorageFileStoreAdapter(storage=storage)
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    working_dir = tmp_path / "working"
    hydrate = await drain(storage.open_hydrate_source(*stored))
    with tarfile.open(fileobj=io.BytesIO(hydrate)) as tar:
        tar.extractall(working_dir, filter="data")
    list_dir = ListDir(
        uow=uow, control_plane=_ListsAWorkingDir(working_dir), file_store=store
    )

    async def names() -> dict[str, list[str]]:
        return {
            path: sorted(
                e.name
                for e in (
                    await list_dir(community_id=cid, server_id=sid, rel_path=path)
                ).entries
            )
            for path in ("folder", "other")
        }

    at_rest = await names()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=uuid.uuid4(),
        ),
    )

    assert at_rest == await names()
    assert at_rest == {"folder": ["random.bin"], "other": [".dir"]}


async def test_list_dir_running_disconnected_worker_raises_unavailable() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(raise_unavailable=True)
    use_case = ListDir(uow=uow, control_plane=cp, file_store=FakeFileStore())

    with pytest.raises(WorkerUnavailableError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=".",
        )


async def test_list_dir_transitional_state_is_unsettled() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STARTING,
            worker=worker,
        ),
    )
    use_case = ListDir(
        uow=uow, control_plane=FakeControlPlane(), file_store=FakeFileStore()
    )
    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=".",
        )


async def test_list_dir_running_traversal_rejected_before_dispatch() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane()
    use_case = ListDir(uow=uow, control_plane=cp, file_store=FakeFileStore())

    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="../escape",
        )
    assert cp.dispatched == []  # rejected before any dispatch


async def test_list_dir_running_file_access_denied_maps_to_invalid_path() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.FILE_ACCESS_DENIED, message="nope")
    )
    use_case = ListDir(uow=uow, control_plane=cp, file_store=FakeFileStore())

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="plugins",
        )
    assert caught.value.reason == "invalid_path"


async def test_list_dir_running_not_a_directory_reason() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=CommandStatus.FILE_ACCESS_DENIED,
            file_access_reason=FileAccessReason.NOT_A_DIRECTORY,
        )
    )
    use_case = ListDir(uow=uow, control_plane=cp, file_store=FakeFileStore())

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
        )
    assert caught.value.reason == "not_a_directory"


async def test_history_lists_versions() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    store.versions["f"] = ["v2", "v1"]
    use_case = ListFileVersions(uow=uow, file_store=store, users=_NO_USERS)
    assert [
        listed.version.version_id
        for listed in await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )
    ] == ["v2", "v1"]


async def test_read_version_returns_retained_bytes() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    store.version_bytes[("f", "v1")] = b"old-content"
    use_case = ReadFileVersion(uow=uow, file_store=store)
    assert (
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
            version_id="v1",
        )
        == b"old-content"
    )


async def test_read_version_unknown_version_is_not_found() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    use_case = ReadFileVersion(uow=uow, file_store=store)
    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
            version_id="missing",
        )


async def test_read_version_missing_server_is_not_found() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()  # no server seeded
    store = FakeFileStore()
    use_case = ReadFileVersion(uow=uow, file_store=store)
    with pytest.raises(ServerNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
            version_id="v1",
        )


async def test_rollback_at_rest_calls_store() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
        ),
    )
    store = FakeFileStore()
    use_case = RollbackFile(uow=uow, file_store=store)
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="f",
        version_id="v1",
    )
    assert store.rollbacks == [("f", "v1")]


async def test_rollback_running_is_not_stopped() -> None:
    community, server_id, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=worker,
        ),
    )
    store = FakeFileStore()
    use_case = RollbackFile(uow=uow, file_store=store)
    with pytest.raises(ServerNotStoppedError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
            version_id="v1",
        )
    assert store.rollbacks == []


# --- upload: state branching + validation + extraction ---------------------


def _stopped_uow(
    community: uuid.UUID, server_id: uuid.UUID, *, game_port: int | None = None
) -> FakeUnitOfWork:
    uow = FakeUnitOfWork()
    server = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
    )
    server.game_port = game_port
    _seed(uow, server)
    return uow


def _running_uow(community: uuid.UUID, server_id: uuid.UUID) -> FakeUnitOfWork:
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker=uuid.uuid4(),
        ),
    )
    return uow


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tar_gz_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_upload_at_rest_writes_single_file() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path="plugins",
        filename="mod.jar",
        content=io.BytesIO(b"jar-bytes"),
        extract=False,
    )
    assert store.files["plugins/mod.jar"] == b"jar-bytes"


async def test_upload_root_dir_joins_filename_only() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename="server.properties",
        content=io.BytesIO(b"x"),
        extract=False,
    )
    assert store.files["server.properties"] == b"x"


async def test_upload_running_is_unsettled() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_running_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="f",
            content=io.BytesIO(b"x"),
            extract=False,
        )
    assert store.files == {}


async def test_upload_traversal_dir_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id), file_store=FakeFileStore()
    )
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path="../escape",
            filename="f",
            content=io.BytesIO(b"x"),
            extract=False,
        )


async def test_upload_traversal_filename_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id), file_store=FakeFileStore()
    )
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="../escape",
            content=io.BytesIO(b"x"),
            extract=False,
        )


async def test_upload_over_cap_is_too_large() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id), file_store=FakeFileStore()
    )
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="big.bin",
            content=io.BytesIO(b"x" * (MAX_UPLOAD_BYTES + 1)),
            extract=False,
        )


async def test_upload_extract_zip_writes_each_entry() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    archive = _zip_bytes({"a.txt": b"A", "nested/b.txt": b"B"})
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path="datapacks",
        filename="pack.zip",
        content=io.BytesIO(archive),
        extract=True,
    )
    assert store.files["datapacks/a.txt"] == b"A"
    assert store.files["datapacks/nested/b.txt"] == b"B"


async def test_upload_extract_tar_gz_writes_each_entry() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    archive = _tar_gz_bytes({"a.txt": b"A", "nested/b.txt": b"B"})
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename="pack.tar.gz",
        content=io.BytesIO(archive),
        extract=True,
    )
    assert store.files["a.txt"] == b"A"
    assert store.files["nested/b.txt"] == b"B"


_SPOOLED_MEMBER = random.randbytes(3 * 1024 * 1024)


@pytest.mark.parametrize(
    ("filename", "content", "extract"),
    [
        pytest.param("big.bin", _SPOOLED_MEMBER, False, id="file"),
        pytest.param(
            "big.zip", _zip_bytes({"big.bin": _SPOOLED_MEMBER}), True, id="zip"
        ),
        pytest.param(
            "big.tar.gz",
            _tar_gz_bytes({"big.bin": _SPOOLED_MEMBER}),
            True,
            id="tar-gz",
        ),
    ],
)
async def test_upload_reads_its_spool_only_off_the_event_loop(
    filename: str, content: bytes, extract: bool
) -> None:
    # The upload reads the request's spooled part itself (issue #3365): an
    # extract on the archive pool, a file as the store writes it, every read on
    # another thread, so a large upload stalls no other request.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    spool = ThreadRecordingSpool(content)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename=filename,
        content=spool,
        extract=extract,
    )

    assert store.files["big.bin"] == _SPOOLED_MEMBER
    assert spool.readers
    assert threading.get_ident() not in spool.readers


async def test_a_fault_reading_the_spool_fails_the_extract() -> None:
    # The extract reads the request's spool (issue #3365), a file of the API's
    # own. A fault on any one of its reads fails the upload with that fault, as
    # a storage fault, and writes nothing. The zip reader's own error handling
    # took it for an archive that does not read: 422 invalid_archive.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    filename, archive = "pack.zip", _zip_bytes({"a.txt": b"A", "b/c.txt": b"C"})
    clean = FaultingSpool(archive)
    await UploadFile(
        uow=_stopped_uow(community, server_id), file_store=FakeFileStore()
    )(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename=filename,
        content=clean,
        extract=True,
    )

    for fault_on in range(1, clean.reads + 1):
        store = FakeFileStore()
        use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
        with pytest.raises(OSError) as raised:
            await use_case(
                community_id=CommunityId(community),
                server_id=ServerId(server_id),
                dir_path=".",
                filename=filename,
                content=FaultingSpool(archive, fault_on=fault_on),
                extract=True,
            )
        assert raised.value.errno == errno.EIO, fault_on
        assert store.writes == [], fault_on


class _FullDisk(io.BytesIO):
    """A temporary file on a full disk: every write fails with ``ENOSPC``."""

    def write(self, buffer: Buffer, /) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")


async def test_a_fault_writing_the_spill_fails_the_extract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The extract decompresses the members into a temporary file of the API's
    # own (issue #3365). A fault writing it, a full disk say, fails the upload
    # with that fault, as a storage fault, and writes nothing: it is no fault of
    # the archive's.
    monkeypatch.setattr(tempfile, "TemporaryFile", _FullDisk)
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(OSError) as raised:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.zip",
            content=io.BytesIO(_zip_bytes({"a.txt": b"A"})),
            extract=True,
        )
    assert raised.value.errno == errno.ENOSPC
    assert store.writes == []


def test_a_spilled_member_reads_nothing_once_the_spill_is_closed() -> None:
    # A write reads its member on a thread of its own, which runs on past a
    # cancelled request and so past the spill's close (issue #3365). The
    # spill's descriptor may name another file by then: the read fails rather
    # than write that file's bytes into the working set.
    with files.ArchiveSpill() as spill:
        spill.fill(
            "pack.zip",
            io.BytesIO(_zip_bytes({"a.txt": b"A" * 64})),
            max_bytes=1024,
            max_entries=10,
        )
        [member] = spill.members
        view = spill.open(member)

    with tempfile.TemporaryFile() as other:
        other.write(b"B" * 64)
        other.flush()
        with pytest.raises(ValueError):
            view.read()


async def test_upload_extract_zip_slip_entry_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    archive = _zip_bytes({"../escape.txt": b"pwned"})
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="evil.zip",
            content=io.BytesIO(archive),
            extract=True,
        )


async def test_upload_extract_rejection_at_entry_n_writes_nothing() -> None:
    # The atomic-extraction posture (#269): a mid-archive rejection (here a
    # zip-slip entry preceded by valid entries) leaves NOTHING written. The
    # validate-first pass refuses the whole archive before the write pass begins.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    archive = _zip_bytes(
        {
            "a.txt": b"A",
            "nested/b.txt": b"B",
            "../escape.txt": b"pwned",
            "c.txt": b"C",
        }
    )
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path="datapacks",
            filename="evil.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert store.files == {}
    assert store.writes == []


async def test_upload_extract_size_cap_rejection_writes_nothing() -> None:
    # A cumulative-size cap breach mid-archive (a later member trips the cap) must
    # leave nothing written, not the under-cap members preceding it. The members
    # are highly compressible so the raw zip stays under the body cap (the
    # decompression-bomb path), and the first member alone is under the cap so the
    # cap is only crossed by a *later* member -- exercising the mid-archive case.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=4 * 1024 * 1024,
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Three 2 MiB members of zeros: the first fits under the 4 MiB cap, the
        # cumulative total crosses it on the second/third, and the deflated archive
        # is tiny (well under the raw-body cap), so the cumulative-extraction guard
        # is what trips -- not the body-size guard.
        for i in range(3):
            zf.writestr(f"f{i}.bin", b"\x00" * (2 * 1024 * 1024))
    archive = buf.getvalue()
    assert len(archive) <= use_case.max_bytes  # raw body is under the cap

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bomb.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert store.files == {}
    assert store.writes == []


async def test_upload_extract_entry_count_cap_rejection_writes_nothing() -> None:
    # An entry-count cap breach must leave nothing written: the validate-first
    # pass counts the whole archive before the write pass churns N versioned writes.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_entries=5,
    )

    archive = _zip_bytes({f"f{i}.txt": b"x" for i in range(20)})
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="many.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert store.files == {}
    assert store.writes == []


async def test_upload_extract_zip_symlink_entry_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    # A zip member flagged as a unix symlink (S_IFLNK in external attrs).
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 & 0xFFFF) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="evil.zip",
            content=io.BytesIO(buf.getvalue()),
            extract=True,
        )


async def test_upload_extract_over_size_cap_is_too_large() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    # Inject a tiny cap so the fixture stays small: deflating hundreds of MiB to
    # get past the production cap is CPU-bound and slow (#3755).
    cap = 1024 * 1024
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=cap,
    )

    # A highly compressible payload: the archive is tiny (passes the raw-upload
    # cap) but the cumulative extracted size exceeds it: the decompression-bomb
    # guard. Each member alone is under the cap, so only the running total trips
    # it. Use deflate so the zeros compress to almost nothing.
    member = cap // 4
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(6):
            zf.writestr(f"f{i}.bin", b"\x00" * member)
    archive = buf.getvalue()
    assert len(archive) <= cap  # raw upload is under the cap
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bomb.zip",
            content=io.BytesIO(archive),
            extract=True,
        )


async def test_upload_extract_tar_over_size_cap_is_too_large() -> None:
    # The tar.gz twin of the zip test above: each member alone is under the
    # injected cap, so only the running total across members trips it (#3760).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    cap = 1024 * 1024
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=cap,
    )

    member = cap // 4
    archive = _tar_gz_bytes({f"f{i}.bin": b"\x00" * member for i in range(6)})
    assert len(archive) <= cap  # raw upload is under the cap
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bomb.tar.gz",
            content=io.BytesIO(archive),
            extract=True,
        )


async def test_upload_extract_single_entry_bomb_aborts_mid_decompression() -> None:
    # One zip member that inflates far past the cap. With the per-member streamed
    # read, the cap trips during decompression — the full member is never
    # materialized. Inject a tiny cap so the fixture stays a few MiB (fast), not
    # multi-GiB: the archive is one highly compressible member, the use case cap
    # is 1 MiB, so the guard fires after ~1 MiB is decoded.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=1024 * 1024,
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 8 MiB of zeros in a single member -> deflates to a tiny archive but
        # would inflate well past the 1 MiB cap if read whole.
        zf.writestr("huge.bin", b"\x00" * (8 * 1024 * 1024))
    archive = buf.getvalue()

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bomb.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert store.files == {}  # nothing written before the guard tripped


def _zeros_zip(name: str, method: int) -> bytes:
    """A zip whose one member, ``name``, is 64 MiB of zeros compressed in ``method``.

    Written 1 MiB at a time. The bzip2 zip is under 300 bytes, the LZMA zip about
    10 KB (issue #4993).
    """

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=method) as zf, zf.open(name, "w") as out:
        for _ in range(64):
            out.write(bytes(1024 * 1024))
    return buf.getvalue()


# The methods ``zipfile`` inflates with no limit on one read (issue #4993).
_INFLATING_METHODS = [
    pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
    pytest.param(zipfile.ZIP_LZMA, id="lzma"),
]


@pytest.mark.parametrize("method", _INFLATING_METHODS)
def test_validate_archive_reads_a_bzip2_or_lzma_member_in_bounded_memory(
    method: int,
) -> None:
    # One read of a bzip2 or LZMA member inflated all of it: this 64 MiB member
    # peaked at 141 and 149 MiB (issue #4993).
    content = io.BytesIO(_zeros_zip("big.bin", method))

    tracemalloc.start()
    try:
        files._validate_archive(
            "upload.zip",
            content,
            max_bytes=files.MAX_UPLOAD_BYTES,
            max_entries=files.MAX_ARCHIVE_ENTRIES,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 16 * 1024 * 1024


async def test_upload_extract_tar_single_member_over_cap_is_too_large() -> None:
    # One tar member alone is over the cap: the cap applies while a member is
    # read, not only to the total of the members before it.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=1024 * 1024,
    )

    payload = b"\x00" * (4 * 1024 * 1024)  # 4 MiB, over the 1 MiB cap
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="big.bin")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    archive = buf.getvalue()

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="big.tar.gz",
            content=io.BytesIO(archive),
            extract=True,
        )


async def test_upload_extract_tar_gnu_sparse_bomb_is_too_large() -> None:
    # An old-GNU sparse member stores one 512-byte data region and declares a
    # real size of 8 MiB; tarfile fills the hole with zeros on read. So a
    # sub-100-byte upload expands past the cap. tarfile reads sparse members but
    # cannot write them, so the sparse fields are patched into a header it built.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    cap = 1024 * 1024
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=cap,
    )

    info = tarfile.TarInfo(name="sparse.bin")
    info.type = tarfile.GNUTYPE_SPARSE
    info.size = 512  # the stored data region
    header = bytearray(info.tobuf(format=tarfile.GNU_FORMAT))
    header[386:410] = b"%011o\x00%011o\x00" % (0, 512)  # sparse map: offset, length
    header[483:495] = b"%011o\x00" % (8 * 1024 * 1024)  # real size
    checksum = sum(header[:148]) + 8 * ord(" ") + sum(header[156:])
    header[148:156] = b"%06o\x00 " % checksum
    archive = gzip.compress(bytes(header) + b"\x00" * 512 + b"\x00" * 1024)
    assert len(archive) <= cap  # raw upload is under the cap
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="sparse.tar.gz",
            content=io.BytesIO(archive),
            extract=True,
        )


async def test_upload_extract_over_entry_count_cap_is_too_large() -> None:
    # Many tiny members: each stays well under the size cap, but the count cap
    # rejects the archive before it can churn N versioned writes.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_entries=5,
    )

    archive = _zip_bytes({f"f{i}.txt": b"x" for i in range(20)})
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="many.zip",
            content=io.BytesIO(archive),
            extract=True,
        )


async def test_upload_extract_tar_over_entry_count_cap_is_too_large() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_entries=5,
    )

    archive = _tar_gz_bytes({f"f{i}.txt": b"x" for i in range(20)})
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="many.tar.gz",
            content=io.BytesIO(archive),
            extract=True,
        )


@pytest.mark.parametrize("build", archive_cap_shapes.OVER_CAP)
async def test_upload_extract_counts_what_tarfile_reads_outside_member_data(
    build: Callable[[], bytes],
) -> None:
    # Skipped sparse data, PAX data and a GNU long name are decompressed as much
    # as member data is, so they count toward the same cap (issue #3810).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=archive_cap_shapes.CAP,
    )

    content = build()
    assert len(content) <= archive_cap_shapes.CAP  # the body itself is under it
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(content),
            extract=True,
        )
    assert store.writes == []


@pytest.mark.parametrize("build", archive_cap_shapes.OVER_THE_BUDGET)
async def test_upload_extract_refuses_extended_headers_over_the_budget(
    build: Callable[[], bytes],
) -> None:
    # tarfile holds an extended header's data whole, so what the walk reads
    # between two members is bounded (issue #3810). The caps are the production
    # ones: only that bound can refuse this archive.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(UnreadableArchiveError) as refused:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(build()),
            extract=True,
        )
    assert refused.value.refusal == archive_cap_shapes.OVER_THE_BUDGET_DETAIL
    assert store.writes == []


@pytest.mark.parametrize(("build", "detail"), archive_cap_shapes.OVER_WHAT_MEMBERS_HOLD)
async def test_upload_extract_refuses_members_that_hold_too_much(
    build: Callable[[], bytes], detail: str
) -> None:
    # tarfile keeps every member, with its names and a copy of the global PAX
    # records, so what they hold is bounded (issue #3810). The caps are the
    # production ones: only that bound can refuse this archive.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(UnreadableArchiveError) as refused:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(build()),
            extract=True,
        )
    assert refused.value.refusal == detail
    assert store.writes == []


@pytest.mark.parametrize("build", archive_cap_shapes.EXTENDED_HEADER_CHAINS)
async def test_upload_extract_refuses_a_chain_of_extended_headers(
    build: Callable[[], bytes],
) -> None:
    # tarfile recurses once per extended header, so a long chain of them raised
    # RecursionError, a 500 (issue #3810).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(UnreadableArchiveError) as refused:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(build()),
            extract=True,
        )
    assert refused.value.refusal is None
    assert store.writes == []


@pytest.mark.parametrize(
    "archive",
    [
        *(
            pytest.param(
                tar_cut_in_a_sparse_extension_block(cut, after={"a.txt": b"A"}),
                id=cut,
            )
            for cut in SPARSE_EXTENSION_CUTS
        ),
        *(
            pytest.param(
                tar_with_an_invalid_sparse_layout(layout, after={"a.txt": b"A"}),
                id=layout,
            )
            for layout in INVALID_SPARSE_LAYOUTS
        ),
    ],
)
async def test_upload_extract_refuses_an_unreadable_sparse_header(
    archive: bytes,
) -> None:
    # The upload reads member headers as the storage walks do (issue #3828): a
    # tar cut inside an old GNU sparse extension block raised IndexError, a
    # 500, and a sparse header no file can have was extracted.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(UnreadableArchiveError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(gzip.compress(archive)),
            extract=True,
        )
    assert store.writes == []


@pytest.mark.parametrize("slack", [0, -1], ids=["at-the-cap", "one-byte-under"])
async def test_upload_extract_holds_a_tar_gz_to_its_cap_to_the_byte(
    slack: int,
) -> None:
    # The cap is the stream's own length: header, data and padding.
    content = _tar_gz_bytes({"a.txt": b"A"})
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_bytes=len(gzip.decompress(content)) + slack,
    )
    upload = use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename="pack.tar.gz",
        content=io.BytesIO(content),
        extract=True,
    )

    if slack:
        with pytest.raises(FileTooLargeError):
            await upload
        assert store.writes == []
    else:
        await upload
        assert dict(store.writes) == {"a.txt": b"A"}


async def test_upload_extract_tar_that_seeks_back_writes_nothing() -> None:
    # A seek back would decompress the stream again from its start, once per
    # sparse member here, so it is refused (issues #3798, #3810). The caps are
    # the production ones. The refusal is EndCheckedReader's: a walk that read
    # on from where it did not seek back would be refused too, later.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(UnreadableArchiveError) as refused:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(archive_cap_shapes.sparse_maps_past_stored_data()),
            extract=True,
        )
    assert str(refused.value.__cause__) == "a member's data runs past the member"
    assert store.writes == []


@pytest.mark.parametrize(
    ("filename", "archive"),
    [
        ("dirs.tar.gz", archive_cap_shapes.directories(5)),
        ("dirs.zip", _zip_bytes({**{f"d{i}/": b"" for i in range(5)}, "a.txt": b"A"})),
    ],
    ids=["tar.gz", "zip"],
)
async def test_upload_extract_counts_directory_members_toward_the_entry_cap(
    filename: str, archive: bytes
) -> None:
    # A directory member carries no bytes and is not written, but it is a member
    # all the same, so it counts toward the entry cap (issues #3810, #3841).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id), file_store=store, max_entries=5
    )

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename=filename,
            content=io.BytesIO(archive),
            extract=True,
        )
    assert store.writes == []


async def test_upload_extract_tar_keeps_no_member_it_walked_past() -> None:
    # ``tarfile`` keeps every member it reads, with its PAX records, unless it
    # is opened not to (issue #3931). 500 members holding 30 MiB of PAX
    # comments, 7.5 Mi characters within the door's limits, are walked one
    # member at a time, in under 12 MiB.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    content = archive_cap_shapes.commented_directories(500, "\U0001f600")

    tracemalloc.start()
    try:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="dirs.tar.gz",
            content=io.BytesIO(content),
            extract=True,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 12 * archive_cap_shapes.MIB
    assert store.writes == [("a.txt", b"A")]


async def test_upload_extract_tar_symlink_member_is_invalid_path() -> None:
    # The tar analogue of the zip-symlink check: a non-regular member (symlink,
    # the common tar vector) is refused before any byte is materialized.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="evil.tar.gz",
            content=io.BytesIO(buf.getvalue()),
            extract=True,
        )
    assert store.files == {}


async def test_upload_extract_unknown_archive_type_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id), file_store=FakeFileStore()
    )
    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="not-an-archive.bin",
            content=io.BytesIO(b"x"),
            extract=True,
        )


# --- an archive that does not read back (issue #3769) -----------------------
#
# Each fixture's bytes do not read back as the archive its filename names. Where
# the reader gets past a first member before it fails, that member is intact, so
# "nothing written" is not vacuous: an extraction that wrote as it read would
# have landed ``a.txt``. The payload is seeded (the same bytes on every run) and
# compressible, so ``b.txt`` is a real deflate stream.

_PAYLOAD = bytes(random.Random(3769).choices(b"abcdefgh", k=64 * 1024))


def _compressed_zip(
    members: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=compression) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _with_a_damaged_member(archive: bytes, name: str, *, at: int = 0) -> bytes:
    """``archive`` with the byte ``at`` into ``name``'s compressed data set to 0xFF.

    At the start of a deflate stream that is block type 3, which deflate
    reserves, so the stream fails on its first byte.
    """

    damaged = bytearray(archive)
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        header = zf.getinfo(name).header_offset
    # The local file header is 30 fixed bytes, then the name and the extra field.
    name_len, extra_len = struct.unpack_from("<HH", damaged, header + 26)
    damaged[header + 30 + name_len + extra_len + at] = 0xFF
    return bytes(damaged)


def _with_its_last_member_encrypted(archive: bytes) -> bytes:
    """``archive`` with its last member flagged encrypted: no read opens it."""

    damaged = bytearray(archive)
    entry = damaged.rfind(b"PK\x01\x02")  # the last central directory entry
    damaged[entry + 8] |= 0x01  # general-purpose flag bit 0: encrypted
    return bytes(damaged)


def _zip_with_an_offset_no_seek_reaches() -> bytes:
    """``a.txt``'s zip64 local-header offset is 2**63, past any seekable position."""

    archive = _zip_bytes({"a.txt": b"A"})
    entry = archive.find(b"PK\x01\x02")
    end = archive.rfind(b"PK\x05\x06")
    name_len, extra_len = struct.unpack_from("<HH", archive, entry + 28)
    zip64 = struct.pack("<HHQ", 0x0001, 8, 2**63)  # header id 1: the zip64 field
    head = bytearray(archive[entry : entry + 46 + name_len])
    struct.pack_into("<H", head, 30, extra_len + len(zip64))
    struct.pack_into("<I", head, 42, 0xFFFFFFFF)  # the offset is in the zip64 field
    central = bytes(head) + zip64 + archive[entry + 46 + name_len : end]
    record = bytearray(archive[end:])
    struct.pack_into("<I", record, 12, len(central))  # the central directory size
    return archive[:entry] + central + bytes(record)


def _zip_whose_data_starts_past_its_end() -> bytes:
    """``a.txt``'s data starts past the end of the body, so its read comes up short.

    Its local header claims a 0xFFFF-byte extra field. ``b.txt``'s central entry
    points far past the body too, or ``zipfile`` would refuse ``a.txt`` as
    overlapping the next member before it reads a byte.
    """

    archive = bytearray(
        _compressed_zip({"a.txt": b"A" * 10, "b.txt": b"B" * 10}, zipfile.ZIP_STORED)
    )
    struct.pack_into("<H", archive, 28, 0xFFFF)  # a.txt's local extra length
    second = archive.find(b"PK\x01\x02", archive.find(b"PK\x01\x02") + 4)
    struct.pack_into("<I", archive, second + 42, 0x7FFFFFFF)  # b.txt's offset
    return bytes(archive)


def _zip_with_a_name_that_is_not_utf8() -> bytes:
    """``a.txt``'s central entry is flagged UTF-8 but its name is not UTF-8."""

    archive = bytearray(_zip_bytes({"a.txt": b"A"}))
    entry = archive.find(b"PK\x01\x02")
    (flags,) = struct.unpack_from("<H", archive, entry + 8)
    struct.pack_into("<H", archive, entry + 8, flags | 0x800)  # bit 11: UTF-8 name
    archive[entry + 46] = 0xFF  # the name's first byte
    return bytes(archive)


def _pax_tar_bytes(members: dict[str, bytes], **pax_headers: str) -> bytes:
    """An uncompressed PAX tar of ``members``, each carrying ``pax_headers``."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.pax_headers = pax_headers
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _tar_gz_with_a_bad_sparse_field() -> bytes:
    """A gzip tar whose PAX ``GNU.sparse.size`` (a GNU sparse field) is not a number.

    ``tarfile`` converts it with a bare ``int()``, so it fails as ``ValueError``,
    which the header read reports as ``ReadError`` (issue #3828).
    """

    return gzip.compress(_pax_tar_bytes({"a.txt": b"A"}, **{"GNU.sparse.size": "x"}))


def _tar_gz_damaged_deep_inside_a_member() -> bytes:
    """A gzip tar whose deflate stream turns invalid 384 KiB into ``a.bin``'s data.

    ``tarfile`` wraps a ``zlib.error`` met while it reads a header, but not one
    met while a member's data is read; the damage lies past what the gzip reader
    reads ahead of the header, so it is met in the data.
    """

    raw = _pax_tar_bytes({"a.bin": b"\x00" * (512 * 1024)})
    stream = zlib.compressobj(wbits=31)  # gzip framing
    head = stream.compress(raw[: 384 * 1024]) + stream.flush(zlib.Z_FULL_FLUSH)
    return head + b"\xff" * 16  # a deflate block of the type deflate reserves


def _tar_gz_followed_by_a_bad_gzip_member() -> bytes:
    """A gzip tar whose gzip member ends after ``a.txt``; what follows is not gzip.

    The reader goes on to ``b.txt``'s header, which should be in the next member.
    """

    raw = _pax_tar_bytes({"a.txt": b"A", "b.txt": b"B"})
    b_txt = raw.find(b"b.txt") // 512 * 512  # where b.txt's records begin
    return gzip.compress(raw[:b_txt]) + b"not a gzip member"


_ZIP = _compressed_zip({"a.txt": b"A", "b.txt": _PAYLOAD})
_TAR_GZ = _tar_gz_bytes({"a.txt": b"A", "b.txt": _PAYLOAD})
_GARBAGE = b"not an archive " * 256

# --- damage only a read to the gzip end finds (issue #3778) -----------------
#
# ``tarfile`` stops at the tar end-of-archive marker, so it never reads the gzip
# trailer (CRC32 and ISIZE), and it reads a header that does not parse, past the
# first, as that marker. Every archive below read "successfully" before: damage
# only the trailer check catches, a member list cut short, or bytes restore
# never reads. ``b.txt``'s header is the third record, after ``a.txt``'s header
# and its one data record; its 64 KiB of data fill whole records.

_RAW_TAR = _pax_tar_bytes({"a.txt": b"A", "b.txt": _PAYLOAD})
_B_TXT_HEADER = 2 * 512
_B_TXT_END = _B_TXT_HEADER + 512 + len(_PAYLOAD)


def _flipped(data: bytes, at: int) -> bytes:
    """``data`` with the low bit of its byte ``at`` flipped."""

    damaged = bytearray(data)
    damaged[at] ^= 0x01
    return bytes(damaged)


def _tar_gz_with_a_flipped_stored_byte() -> bytes:
    """A gzip tar stored uncompressed (level 0), one byte of ``b.txt`` flipped.

    A stored deflate block holds its bytes verbatim, so the flip changes
    ``b.txt`` and leaves the deflate stream valid: only the CRC32 tells. ``b.txt``
    is 8 KiB, so the body stays under the anonymous request-body limit the
    backup route tests are held to.
    """

    raw = _pax_tar_bytes({"a.txt": b"A", "b.txt": _PAYLOAD[: 8 * 1024]})
    stored = gzip.compress(raw, compresslevel=0)
    return _flipped(stored, stored.index(_PAYLOAD[:64]) + 32)


_DAMAGE_ONLY_THE_GZIP_END_SHOWS = {
    "bad-crc": _flipped(_TAR_GZ, len(_TAR_GZ) - 8),
    "bad-isize": _flipped(_TAR_GZ, len(_TAR_GZ) - 4),
    "flipped-stored-byte": _tar_gz_with_a_flipped_stored_byte(),
    "cut-in-the-trailer": _TAR_GZ[:-1],
    # The damage is made before compressing, so the CRC32 holds and only the tar
    # layer can tell: ``tarfile`` lists ``a.txt`` alone.
    "damaged-second-header": gzip.compress(_flipped(_RAW_TAR, _B_TXT_HEADER)),
    # The same on an empty last member, so only zeros follow the bad header.
    "damaged-last-header": gzip.compress(
        _flipped(_pax_tar_bytes({"a.txt": b"A", "empty.txt": b""}), _B_TXT_HEADER)
    ),
    # What a multi-member gzip cut at a member boundary reads as.
    "no-end-marker": gzip.compress(_RAW_TAR[:_B_TXT_END]),
    "cut-end-marker": gzip.compress(_RAW_TAR[: _B_TXT_END + 100]),
    # Two tars in one gzip stream: restore reads the first alone.
    "data-past-the-end-marker": gzip.compress(
        _RAW_TAR + _pax_tar_bytes({"c.txt": b"C"})
    ),
    "garbage-past-the-gzip-end": _TAR_GZ + b"not a gzip member",
}

_UNREADABLE_ARCHIVES = [
    pytest.param("pack.zip", _ZIP[: len(_ZIP) // 2], id="truncated-zip"),
    pytest.param("pack.zip", _GARBAGE, id="garbage-zip"),
    pytest.param("pack.zip", _with_a_damaged_member(_ZIP, "b.txt"), id="damaged-zip"),
    pytest.param("pack.zip", _with_its_last_member_encrypted(_ZIP), id="encrypted-zip"),
    pytest.param("pack.zip", _zip_with_an_offset_no_seek_reaches(), id="zip64-offset"),
    pytest.param(
        "pack.zip",
        _with_a_damaged_member(
            _compressed_zip({"a.txt": b"A", "b.txt": _PAYLOAD}, zipfile.ZIP_BZIP2),
            "b.txt",
        ),  # the bzip2 stream no longer opens on its BZh magic
        id="damaged-bzip2-zip",
    ),
    pytest.param(
        "pack.zip",
        _with_a_damaged_member(
            _compressed_zip({"a.txt": b"A", "b.txt": _PAYLOAD}, zipfile.ZIP_LZMA),
            "b.txt",
            at=9,  # past zipfile's 4-byte lzma header and 5 property bytes
        ),
        id="damaged-lzma-zip",
    ),
    pytest.param("pack.zip", _zip_whose_data_starts_past_its_end(), id="short-zip"),
    pytest.param("pack.zip", _zip_with_a_name_that_is_not_utf8(), id="non-utf8-zip"),
    # Cut inside b.txt's data, past an intact a.txt.
    pytest.param("pack.tar.gz", _TAR_GZ[: len(_TAR_GZ) // 2], id="truncated-tar-gz"),
    pytest.param("pack.tar.gz", _GARBAGE, id="garbage-tar-gz"),
    pytest.param(
        "pack.tar.gz", _tar_gz_damaged_deep_inside_a_member(), id="damaged-tar-gz"
    ),
    pytest.param(
        "pack.tar.gz", _tar_gz_followed_by_a_bad_gzip_member(), id="bad-gzip-member"
    ),
    pytest.param(
        "pack.tar.gz", _tar_gz_with_a_bad_sparse_field(), id="bad-sparse-tar-gz"
    ),
    *(
        pytest.param("pack.tar.gz", content, id=damage)
        for damage, content in _DAMAGE_ONLY_THE_GZIP_END_SHOWS.items()
    ),
]


# What each archive's reader raises, by its id (issue #3793), so that a fixture
# drifting to another failure, of a sibling member or of another layer, no
# longer passes for its own. A message is pinned only where it is the project's.
_END_MARKER = "the archive does not end at its end-of-archive marker"
_CUT_GZIP = "the gzip stream ended before the end of a member"
_UNREADABLE_ARCHIVE_CAUSES: dict[str, tuple[type[Exception], str]] = {
    "truncated-zip": (zipfile.BadZipFile, ""),
    "garbage-zip": (zipfile.BadZipFile, ""),
    "damaged-zip": (zlib.error, ""),
    "encrypted-zip": (RuntimeError, ""),
    "zip64-offset": (OverflowError, ""),
    "damaged-bzip2-zip": (OSError, ""),
    "damaged-lzma-zip": (lzma.LZMAError, ""),
    "short-zip": (EOFError, ""),
    "non-utf8-zip": (UnicodeDecodeError, ""),
    "truncated-tar-gz": (EOFError, _CUT_GZIP),
    "garbage-tar-gz": (tarfile.ReadError, ""),
    "damaged-tar-gz": (zlib.error, ""),
    "bad-gzip-member": (tarfile.ReadError, ""),
    "bad-sparse-tar-gz": (tarfile.ReadError, "unreadable member header"),
    "bad-crc": (zlib.error, ""),
    "bad-isize": (zlib.error, ""),
    "flipped-stored-byte": (zlib.error, ""),
    "cut-in-the-trailer": (EOFError, _CUT_GZIP),
    "damaged-second-header": (tarfile.ReadError, _END_MARKER),
    "damaged-last-header": (tarfile.ReadError, _END_MARKER),
    "no-end-marker": (tarfile.ReadError, _END_MARKER),
    "cut-end-marker": (tarfile.ReadError, _END_MARKER),
    "data-past-the-end-marker": (
        tarfile.ReadError,
        "data past the end-of-archive marker",
    ),
    "garbage-past-the-gzip-end": (zlib.error, ""),
}


@pytest.mark.parametrize(
    ("filename", "content", "cause", "message"),
    [
        pytest.param(
            *case.values, *_UNREADABLE_ARCHIVE_CAUSES[str(case.id)], id=case.id
        )
        for case in _UNREADABLE_ARCHIVES
    ],
)
async def test_upload_extract_of_an_unreadable_archive_writes_nothing(
    filename: str, content: bytes, cause: type[Exception], message: str
) -> None:
    # The archive reader's own failure is a verdict about the upload, not a
    # server fault. It fires in the validate-first pass, so nothing is written,
    # not even a member read before it.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(UnreadableArchiveError) as refused:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename=filename,
            content=io.BytesIO(content),
            extract=True,
        )
    assert store.writes == []
    assert type(refused.value.__cause__) is cause
    assert message in str(refused.value.__cause__)


# A first member over this cap, then damage the reader reaches only after it.
_CAP = 128 * 1024
_OVER_CAP_TAR_GZ = _tar_gz_bytes({"a.txt": b"\x00" * (2 * _CAP), "b.txt": _PAYLOAD})


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        pytest.param(
            "pack.tar.gz",
            _OVER_CAP_TAR_GZ[: len(_OVER_CAP_TAR_GZ) // 2],  # cut inside b.txt
            id="tar-gz",
        ),
        pytest.param(
            "pack.zip",
            _with_a_damaged_member(
                _compressed_zip({"a.txt": b"\x00" * (2 * _CAP), "b.txt": _PAYLOAD}),
                "b.txt",
            ),
            id="zip",
        ),
    ],
)
async def test_upload_extract_cap_breach_before_the_damage_stays_too_large(
    filename: str, content: bytes
) -> None:
    # The archive is read in order, so a member that breaches the cap before the
    # reader reaches the damage is still the size refusal.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=FakeFileStore(),
        max_bytes=_CAP,
    )

    assert len(content) <= _CAP  # the body itself is under the cap
    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename=filename,
            content=io.BytesIO(content),
            extract=True,
        )


async def test_upload_extract_counts_the_zeros_past_the_end_marker_toward_the_cap() -> (
    None
):
    # The read on to the gzip end decompresses whatever follows the end-of-archive
    # marker, so it counts toward the same cap as member data (issue #3778).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = UploadFile(
        uow=_stopped_uow(community, server_id),
        file_store=FakeFileStore(),
        max_bytes=_CAP,
    )

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(
                gzip.compress(_pax_tar_bytes({"a.txt": b"A"}) + bytes(2 * _CAP))
            ),
            extract=True,
        )


# --- a tar.gz from each producer reads to its gzip end (issue #3778) --------
#
# The read on past the end-of-archive marker takes only zeros, so it must not
# refuse what real producers write there: two zero blocks, then zeros up to the
# producer's record size (none at all with GNU tar's ``-b 1``).

_PRODUCED = {"notes.txt": b"N\n", "world/level.dat": _PAYLOAD}


def _gnu_tar_on_path() -> bool:
    if shutil.which("tar") is None:
        return False
    version = subprocess.run(
        ["tar", "--version"], capture_output=True, text=True, timeout=60
    )
    return "GNU tar" in version.stdout


_needs_gnu_tar = pytest.mark.skipif(not _gnu_tar_on_path(), reason="no GNU tar")


def _produced_tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    for name, data in _PRODUCED.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    return root


def _by_the_backup_writer(tmp_path: Path) -> bytes:
    archive = tmp_path / "backup.tar.gz"
    _write_tar_gz(_produced_tree(tmp_path), archive)
    return archive.read_bytes()


def _by_gnu_tar(*options: str) -> Callable[[Path], bytes]:
    def produce(tmp_path: Path) -> bytes:
        archive = tmp_path / "gnu.tar.gz"
        subprocess.run(
            ["tar", "-czf", str(archive), *options]
            + ["-C", str(_produced_tree(tmp_path)), *_PRODUCED],
            check=True,
            timeout=60,
        )
        return archive.read_bytes()

    return produce


_TAR_GZ_PRODUCERS = [
    pytest.param(_by_the_backup_writer, id="backup-writer"),
    pytest.param(lambda _: _tar_gz_bytes(_PRODUCED), id="python-tarfile"),
    # Zero padding after the gzip stream is padding, as gzip itself reads it.
    pytest.param(
        lambda _: _tar_gz_bytes(_PRODUCED) + bytes(1024), id="zero-padded-gzip"
    ),
    pytest.param(_by_gnu_tar(), id="gnu-tar", marks=_needs_gnu_tar),
    pytest.param(_by_gnu_tar("-b", "1"), id="gnu-tar-b1", marks=_needs_gnu_tar),
    pytest.param(_by_gnu_tar("-b", "64"), id="gnu-tar-b64", marks=_needs_gnu_tar),
]


@pytest.mark.parametrize("produce", _TAR_GZ_PRODUCERS)
async def test_upload_extract_writes_every_member_of_a_tar_gz_from_each_producer(
    produce: Callable[[Path], bytes], tmp_path: Path
) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename="pack.tar.gz",
        content=io.BytesIO(produce(tmp_path)),
        extract=True,
    )

    assert dict(store.writes) == _PRODUCED


# What the gzip layer accepts and refuses at every gzip read site (issues #3835,
# #3847). Some are over the request-body limit of the route tests, which share
# the lists above.
_GZIP_ACCEPTED = gzip_shapes.accepted(_pax_tar_bytes(_PRODUCED))
_GZIP_REFUSED = gzip_shapes.refused(_pax_tar_bytes(_PRODUCED))
# The member cap is named, as the header limits are (issue #3918).
_GZIP_REFUSAL = {"over-the-member-cap": "more than 10000 gzip members"}


@pytest.mark.parametrize(
    "content", list(_GZIP_ACCEPTED.values()), ids=list(_GZIP_ACCEPTED)
)
async def test_upload_extract_writes_every_member_of_a_gzip_stream_the_layer_takes(
    content: bytes,
) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename="pack.tar.gz",
        content=io.BytesIO(content),
        extract=True,
    )

    assert dict(store.writes) == _PRODUCED


@pytest.mark.parametrize("shape", list(_GZIP_REFUSED))
async def test_upload_extract_of_a_gzip_stream_the_layer_refuses_writes_nothing(
    shape: str,
) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(UnreadableArchiveError) as refused:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="pack.tar.gz",
            content=io.BytesIO(_GZIP_REFUSED[shape]),
            extract=True,
        )
    assert refused.value.refusal == _GZIP_REFUSAL.get(shape)
    assert store.writes == []


# --- download: state branching + file vs dir -------------------------------


async def test_download_file_stream_at_rest() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = b"motd=hi"
    use_case = DownloadFile(uow=_stopped_uow(community, server_id), file_store=store)

    stream = await use_case.file_stream(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
    )
    out = b"".join([chunk async for chunk in stream])
    assert out == b"motd=hi"


async def test_download_file_stream_is_chunked_for_a_multi_chunk_file() -> None:
    # A file larger than the seam's chunk surfaces as multiple bounded yields
    # (the bounded-memory posture, issue #265): spy that more than one chunk
    # flows for a multi-chunk file.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["world/region.mca"] = b"abcdefghijklmnop"  # > the fake's 4-byte chunk
    use_case = DownloadFile(uow=_stopped_uow(community, server_id), file_store=store)

    stream = await use_case.file_stream(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world/region.mca",
    )
    chunks = [chunk async for chunk in stream]
    assert len(chunks) > 1
    assert b"".join(chunks) == b"abcdefghijklmnop"


async def test_download_file_size_reads_parent_listing() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [
        FileEntry(name="region.mca", kind=FileEntryKind.FILE, size=16)
    ]
    use_case = DownloadFile(uow=_stopped_uow(community, server_id), file_store=store)

    size = await use_case.file_size(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world/region.mca",
    )
    assert size == 16


async def test_download_running_is_unsettled() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = DownloadFile(
        uow=_running_uow(community, server_id), file_store=FakeFileStore()
    )
    with pytest.raises(ServerFilesUnsettledError):
        await use_case.file_stream(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )


async def test_download_dir_zip_at_rest() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    # The directory this asks for, seeded (issue #2976) -- against production an
    # unseeded one is a 404 -- and populated, with a sibling outside it, so what
    # the test reads back is the archive of THAT subtree. It used to assert the
    # fake's placeholder ``b"zip-bytes"``, which pinned the fake rather than a
    # download (issue #3091).
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=5)]
    store.files["world/level.dat"] = b"level"
    store.files["server.properties"] = b"motd=hi"
    use_case = DownloadFile(uow=_stopped_uow(community, server_id), file_store=store)

    stream = await use_case.dir_zip(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world",
    )
    blob = b"".join([chunk async for chunk in stream])
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        assert {name: zf.read(name) for name in zf.namelist()} == {
            "level.dat": b"level"
        }


async def test_download_is_dir_true_for_root() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = DownloadFile(
        uow=_stopped_uow(community, server_id), file_store=FakeFileStore()
    )
    assert await use_case.is_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=".",
    )


async def test_download_is_dir_false_for_file() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = b"x"
    store.missing = True  # list_dir raises -> falls through to read_file
    use_case = DownloadFile(uow=_stopped_uow(community, server_id), file_store=store)

    assert not await use_case.is_dir(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
    )


# --- delete (file / directory, issue #259) ---------------------------------


async def test_delete_file_at_rest_removes_file() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["plugins/old.jar"] = b"x"
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="plugins/old.jar",
    )
    assert store.deleted_files == ["plugins/old.jar"]
    assert "plugins/old.jar" not in store.files


async def test_delete_directory_at_rest_removes_subtree() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=1)]
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world",
    )
    assert store.deleted_dirs == ["world"]
    assert store.deleted_files == []


async def test_delete_missing_is_file_not_found() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()  # neither a known dir nor a file
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="nope",
        )


async def test_delete_root_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=".",
        )


async def test_delete_running_is_unsettled() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["f"] = b"x"
    use_case = DeleteFile(uow=_running_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="f",
        )
    assert store.deleted_files == []


async def test_delete_leaf_symlink_dispatches_to_delete_file() -> None:
    """A leaf link's ``_path_is_dir`` probe refuses; DELETE routes it to a file
    delete anyway (issue #2429).

    The listing shows the link, so the delete button must remove it. The probe
    that tells file from directory raises ``symlink_refused`` on a leaf link
    (post #2432), so DELETE treats that as "not a directory" and dispatches to
    ``delete_file``, which unlinks the dirent -- rather than propagating the 422
    that leaves a now-visible broken link undeletable.
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_leaves.add("alias")
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="alias",
    )

    assert store.deleted_files == ["alias"]
    assert "alias" not in store.symlink_leaves


async def test_delete_through_an_intermediate_symlink_still_refuses() -> None:
    """The delete dispatch does not defeat the adapter's intermediate refusal.

    Routing a leaf link to ``delete_file`` must not turn a path that resolves
    THROUGH a link into a delete: the adapter still refuses it (#2432), so the
    422 propagates rather than a spurious 204 (issue #2429).
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_through.add("alias/inner")
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="alias/inner",
        )
    assert caught.value.reason == "symlink_refused"
    assert store.deleted_files == []


async def test_delete_of_a_symlink_loop_is_still_not_found() -> None:
    """A self-looping link stays a 404, and stays on disk (issue #2817).

    Every other link shape is REFUSED by the listing, so the file-vs-directory
    probe never has to decide about it. A loop is the exception: the adapter's
    resolve leaves it literal, so nothing raises the symlink refusal and ELOOP
    lands in the "nothing listable/readable here" errno sets — the probe's miss
    branch runs, and what it asks there decides the answer. Asking whether the
    NAME is occupied says yes (a link occupies its name, #2426) and would delete
    the dirent; asking for the file's first byte, as a read does, keeps the 404
    this has always returned.
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_loops.add("loop")
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="loop",
        )
    assert store.deleted_files == []
    assert "loop" in store.symlink_loops


async def test_rename_of_a_symlink_loop_source_is_still_not_found() -> None:
    """The rename side of the same path (issue #2817).

    Resolving the loop as "a file" hands it to ``rename_file``, whose own resolve
    refuses a leaf link — turning the 404 into a 422 ``symlink_refused``. The
    probe answers 404 before the mutation is ever reached.
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_loops.add("loop")
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="loop",
            to_path="moved",
        )


class _BodyReadTrapFileStore(FakeFileStore):
    """Fails if a file's BODY is read to answer file-vs-directory (issue #2817).

    The probe confirmed a non-directory by reading the whole object back, so a
    delete or rename of a multi-GiB file pulled all of it into memory before
    doing anything with it. Opening the stream is not the problem — locating the
    file is what answers the question, and one chunk is what that costs — so the
    trap allows exactly one chunk and fails on the second. Both the whole-bytes
    seam and a stream drained past its first chunk redden.
    """

    async def read_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        raise AssertionError(f"read the whole body of {rel_path!r}")

    def open_file_stream(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        inner = super().open_file_stream(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )

        async def _gen() -> AsyncIterator[bytes]:
            chunks = 0
            async for chunk in inner:
                chunks += 1
                if chunks > 1:
                    raise AssertionError(
                        f"drained {chunks} chunks of {rel_path!r}; one locates it"
                    )
                yield chunk

        return _gen()


async def test_delete_file_resolves_its_kind_without_reading_the_body() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _BodyReadTrapFileStore()
    store.files["world/region.mca"] = b"pretend these are gigabytes"
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="world/region.mca",
    )

    assert store.deleted_files == ["world/region.mca"]


# --- mkdir (issue #259) ----------------------------------------------------


async def test_make_dir_at_rest_creates_directory() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="datapacks",
    )
    assert store.made_dirs == ["datapacks"]


async def test_make_dir_traversal_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = MakeDir(
        uow=_stopped_uow(community, server_id), file_store=FakeFileStore()
    )

    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="../escape",
        )


async def test_make_dir_running_is_unsettled() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_running_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="datapacks",
        )
    assert store.made_dirs == []


@pytest.mark.parametrize("path", [".", ""])
async def test_make_dir_root_path_is_invalid(path: str) -> None:
    """make_dir on the root path ('.' or '') is 422: the root always exists (#1944)."""
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=path,
        )
    assert store.made_dirs == []


# --- rename (issue #259) ---------------------------------------------------


async def test_rename_at_rest_moves_file() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["old.txt"] = b"payload"
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="old.txt",
        to_path="new.txt",
    )
    # Atomic rename via rename_file: dest present, source gone, no version capture.
    assert store.files.get("new.txt") == b"payload"
    assert "old.txt" not in store.files


async def test_rename_file_resolves_its_kind_without_reading_the_body() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _BodyReadTrapFileStore()
    store.files["world/region.mca"] = b"pretend these are gigabytes"
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="world/region.mca",
        to_path="world/region.mca.bak",
    )

    assert store.files.get("world/region.mca.bak") == b"pretend these are gigabytes"


async def test_rename_missing_source_is_file_not_found() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="ghost.txt",
            to_path="new.txt",
        )


async def test_rename_existing_destination_is_conflict() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["old.txt"] = b"a"
    store.files["taken.txt"] = b"b"
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(FileAlreadyExistsError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="old.txt",
            to_path="taken.txt",
        )
    # Nothing moved: the source survives and the destination is untouched.
    assert store.files["old.txt"] == b"a"
    assert store.files["taken.txt"] == b"b"
    assert store.deleted_files == []


async def test_rename_traversal_path_is_invalid() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="old.txt",
            to_path="../escape",
        )


async def test_rename_running_is_unsettled() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["old.txt"] = b"x"
    use_case = RenameFile(uow=_running_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="old.txt",
            to_path="new.txt",
        )
    assert store.deleted_files == []


def test_rename_docstring_notes_atomic_rename() -> None:
    # File rename delegates to rename_file which is atomic (issue #1164).
    doc = RenameFile.__doc__ or ""
    assert "atomic" in doc.lower()


# --- directory rename (issue #1191) ----------------------------------------


async def test_rename_dir_at_rest_moves_directory() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["old_world"] = [
        FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=4)
    ]
    store.files["old_world/level.dat"] = b"data"
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="old_world",
        to_path="world",
    )
    assert store.renamed_dirs == [("old_world", "world")]
    # File path was not touched — directory rename delegates to rename_dir.
    assert store.deleted_files == []


async def test_rename_dir_missing_source_is_not_found() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="ghost",
            to_path="world",
        )


async def test_rename_dir_existing_destination_is_conflict() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["old_world"] = [
        FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=4)
    ]
    store.dirs["taken"] = [FileEntry(name="x.dat", kind=FileEntryKind.FILE, size=1)]
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(FileAlreadyExistsError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="old_world",
            to_path="taken",
        )
    assert store.renamed_dirs == []


async def test_rename_dir_self_is_noop() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["world"] = [FileEntry(name="level.dat", kind=FileEntryKind.FILE, size=4)]
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="world",
        to_path="world",
    )
    assert store.renamed_dirs == []
    assert store.deleted_files == []


# --- search (name / content, issue #259) -----------------------------------


def _search_store() -> FakeFileStore:
    """A small two-level tree for the search walk."""

    store = FakeFileStore()
    store.dirs["."] = [
        FileEntry(name="server.properties", kind=FileEntryKind.FILE, size=3),
        FileEntry(name="config", kind=FileEntryKind.DIRECTORY, size=0),
    ]
    store.dirs["config"] = [
        FileEntry(name="ops.json", kind=FileEntryKind.FILE, size=2),
        FileEntry(name="motd.txt", kind=FileEntryKind.FILE, size=5),
    ]
    store.files["server.properties"] = b"motd=hello"
    store.files["config/ops.json"] = b"[]"
    store.files["config/motd.txt"] = b"hello world"
    return store


async def test_search_by_name_matches_basename_case_insensitive() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id), file_store=_search_store()
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="MOTD",
        by="name",
        max_results=100,
    )
    assert set(result.paths) == {"config/motd.txt"}
    assert result.truncated is False


async def test_search_by_content_matches_substring() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id), file_store=_search_store()
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="hello",
        by="content",
        max_results=100,
    )
    assert set(result.paths) == {"server.properties", "config/motd.txt"}


async def test_search_content_skips_oversized_files() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _search_store()
    store.files["config/motd.txt"] = b"hello" + b"x" * 1000
    store.dirs["config"] = [
        FileEntry(name="ops.json", kind=FileEntryKind.FILE, size=2),
        FileEntry(name="motd.txt", kind=FileEntryKind.FILE, size=1005),
    ]
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_file_bytes=10,  # below the motd file size -> skipped
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="hello",
        by="content",
        max_results=100,
    )
    # The oversized motd file is skipped; only the small properties file matches.
    assert set(result.paths) == {"server.properties"}


async def test_search_content_skips_oversized_file_without_reading_it() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _search_store()
    # Mark config/motd.txt as oversized via its listed size; its bytes still hold
    # the needle, so a read would match — proving the skip gates on size BEFORE
    # any read_file call rather than reading first and discarding.
    store.dirs["config"] = [
        FileEntry(name="ops.json", kind=FileEntryKind.FILE, size=2),
        FileEntry(name="motd.txt", kind=FileEntryKind.FILE, size=1000),
    ]
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_file_bytes=10,  # below the listed motd size -> skipped pre-read
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="hello",
        by="content",
        max_results=100,
    )
    assert set(result.paths) == {"server.properties"}
    assert "config/motd.txt" not in store.read_paths


async def test_search_content_skips_a_listed_file_it_cannot_read() -> None:
    """One unreadable entry is skipped, not allowed to abort the whole search.

    A listing describes every dirent, including ones no read will serve: a file
    deleted between the listing and its read is the miss this pins (a dangling
    symlink is listed too, but its read is the refusal — issue #2432 — which the
    fs-backed tests cover). Failing the search over one such entry would cost the
    operator every other match.
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _search_store()
    store.dirs["config"] = [
        *store.dirs["config"],
        FileEntry(name="broken", kind=FileEntryKind.FILE, size=7),
    ]
    use_case = SearchFiles(uow=_stopped_uow(community, server_id), file_store=store)

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="hello",
        by="content",
        max_results=100,
    )
    assert set(result.paths) == {"server.properties", "config/motd.txt"}


class _VanishingDirFileStore(FakeFileStore):
    """Deletes ``victim`` from the tree as soon as any directory is listed.

    Reproduces the real race: the walk sees the subdirectory in its parent's
    listing, and by the time it pops that subdirectory off the stack the
    directory is gone, so its own ``list_dir`` is the modelled miss.
    """

    def __init__(self, victim: str) -> None:
        super().__init__()
        self._victim = victim

    async def list_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileEntry]:
        entries = await super().list_dir(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )
        self.dirs.pop(self._victim, None)
        return entries


async def test_search_skips_a_subdirectory_that_vanishes_mid_walk() -> None:
    """A subdirectory deleted mid-walk is skipped, not allowed to abort the search.

    A search is a read-only pass over a live working set, so a directory going
    away while it runs is ordinary. Losing every other match because one
    subdirectory was deleted between its parent's listing and the descent into
    it would be a bad trade.
    """

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _VanishingDirFileStore(victim="plugins")
    store.dirs["."] = [
        FileEntry(name="config", kind=FileEntryKind.DIRECTORY, size=0),
        FileEntry(name="plugins", kind=FileEntryKind.DIRECTORY, size=0),
    ]
    store.dirs["config"] = [
        FileEntry(name="motd.txt", kind=FileEntryKind.FILE, size=11)
    ]
    store.dirs["plugins"] = [
        FileEntry(name="greeting.txt", kind=FileEntryKind.FILE, size=5)
    ]
    store.files["config/motd.txt"] = b"hello world"
    store.files["plugins/greeting.txt"] = b"hello"
    use_case = SearchFiles(uow=_stopped_uow(community, server_id), file_store=store)

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="txt",
        by="name",
        max_results=100,
    )
    # The walk descends into the vanished directory FIRST (depth-first pops it
    # off the stack before its sibling), so the surviving match can only be
    # reported if the miss did not abort the walk.
    assert set(result.paths) == {"config/motd.txt"}
    assert result.truncated is False


async def test_search_surfaces_a_subdirectory_it_cannot_list() -> None:
    """Only the vanished-directory miss is skipped; every other failure surfaces.

    A permission failure or an I/O error is not the delete race — reporting a
    silently short result set for one would hide a real fault.
    """

    class _UnreadableDirFileStore(FakeFileStore):
        async def list_dir(
            self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
        ) -> list[FileEntry]:
            if rel_path == "config":
                raise PermissionError(rel_path)
            return await super().list_dir(
                community_id=community_id, server_id=server_id, rel_path=rel_path
            )

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _UnreadableDirFileStore()
    store.dirs["."] = [FileEntry(name="config", kind=FileEntryKind.DIRECTORY, size=0)]
    use_case = SearchFiles(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(PermissionError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            query="txt",
            by="name",
            max_results=100,
        )


async def test_search_skips_a_subdirectory_whose_listing_is_refused() -> None:
    """A listing refused as a traversal is skipped like the vanished one (#2427).

    A listed directory that has become a link out of the working set is refused
    rather than missed, and losing every other match over one such entry is the
    same bad trade. The zip walk treats it identically.
    """

    class _EscapingDirFileStore(FakeFileStore):
        async def list_dir(
            self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
        ) -> list[FileEntry]:
            if rel_path == "plugins":
                raise InvalidFilePathError(rel_path)
            return await super().list_dir(
                community_id=community_id, server_id=server_id, rel_path=rel_path
            )

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _EscapingDirFileStore()
    store.dirs["."] = [
        FileEntry(name="config", kind=FileEntryKind.DIRECTORY, size=0),
        FileEntry(name="plugins", kind=FileEntryKind.DIRECTORY, size=0),
    ]
    store.dirs["config"] = [
        FileEntry(name="motd.txt", kind=FileEntryKind.FILE, size=11)
    ]
    use_case = SearchFiles(uow=_stopped_uow(community, server_id), file_store=store)

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="txt",
        by="name",
        max_results=100,
    )

    assert set(result.paths) == {"config/motd.txt"}


async def test_search_by_name_returns_a_dirent_no_download_can_fetch() -> None:
    """A name hit is a dirent, including one that names nothing fetchable (#2438).

    A directory listing describes every child it found (#2418) and the name
    branch reports what the listing reports, so the file browser shows these
    entries too. Fetching such a hit gets what fetching it from the browser
    gets — the read seam's refusal, which decides containment first, on the
    resolved target: a link resolving outside the working set is an escape
    (422) even when its target does not exist, and one resolving inside is the
    modelled miss (404) whether it dangles or names a real file. Dropping them
    here would leave the search and the listing disagreeing about the same
    tree, so they are returned.
    """

    class _RefusingLeafFileStore(FakeFileStore):
        async def read_file(
            self,
            *,
            community_id: CommunityId,
            server_id: ServerId,
            rel_path: str,
            max_bytes: int | None = None,
        ) -> bytes:
            if rel_path == "config/outside.txt":
                raise InvalidFilePathError(rel_path)
            return await super().read_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                max_bytes=max_bytes,
            )

    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = _RefusingLeafFileStore()
    store.dirs["."] = [FileEntry(name="config", kind=FileEntryKind.DIRECTORY, size=0)]
    store.dirs["config"] = [
        # A link resolving outside the working set: listed, but its read is
        # refused as an escape.
        FileEntry(name="outside.txt", kind=FileEntryKind.FILE, size=9),
        # A link resolving inside it: listed, but nothing readable is behind
        # the dirent, so its read is the modelled miss.
        FileEntry(name="dangling.txt", kind=FileEntryKind.FILE, size=7),
    ]
    use_case = SearchFiles(uow=_stopped_uow(community, server_id), file_store=store)

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="txt",
        by="name",
        max_results=100,
    )

    assert set(result.paths) == {"config/outside.txt", "config/dangling.txt"}


async def test_search_content_aggregate_scan_cap_sets_truncated() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["."] = [
        FileEntry(name=f"f{i}.txt", kind=FileEntryKind.FILE, size=1) for i in range(5)
    ]
    for i in range(5):
        store.files[f"f{i}.txt"] = b"x"  # no match for the needle
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id),
        file_store=store,
        max_scanned=3,  # fewer than the 5 files present
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="zzz",  # matches nothing, so results never truncate
        by="content",
        max_results=100,
    )
    # No matches, but the scan stopped at the aggregate cap -> truncated.
    assert result.paths == []
    assert result.truncated is True
    assert len(store.read_paths) == 3


def test_max_search_scanned_is_ten_thousand() -> None:
    assert MAX_SEARCH_SCANNED == 10_000


async def test_search_bounds_results_and_sets_truncated() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id), file_store=_search_store()
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="",  # empty substring matches every basename
        by="name",
        max_results=2,
    )
    assert len(result.paths) == 2
    assert result.truncated is True


async def test_search_caps_max_results_at_ceiling() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id), file_store=_search_store()
    )

    # A caller asking for more than the ceiling is clamped to it; with only 3
    # files total it cannot truncate, proving the clamp does not over-collect.
    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        query="",
        by="name",
        max_results=MAX_SEARCH_RESULTS * 10,
    )
    assert len(result.paths) == 3
    assert result.truncated is False


async def test_search_invalid_by_is_invalid_path() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = SearchFiles(
        uow=_stopped_uow(community, server_id), file_store=_search_store()
    )

    with pytest.raises(InvalidFilePathError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            query="x",
            by="regex",
            max_results=10,
        )


async def test_search_running_is_unsettled() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    use_case = SearchFiles(
        uow=_running_uow(community, server_id), file_store=_search_store()
    )

    with pytest.raises(ServerFilesUnsettledError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            query="x",
            by="name",
            max_results=10,
        )


# --- platform-managed keys on the sibling write paths (issue #2809) --------
#
# The PUT guard (#2623) is not the only door to the root ``server.properties``:
# a delete destroys ``rcon.password``, a rename removes it (or publishes
# arbitrary content under the name), an upload overwrites the file directly or
# through an archive member, and a rollback reinstates a stale ``server-port``.
# Every one of them is the same invariant -- no files-API path CHANGES a key the
# platform owns -- so each is guarded against the authoritative copy, and an
# operation that leaves those keys byte-identical still goes through.


_KEYS_FREE_PROPS = b"motd=hi\nmax-players=20\n"


async def test_delete_root_properties_with_platform_keys_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
        )
    assert excinfo.value.key == "enable-rcon"  # first offending key, sorted
    assert store.deleted_files == []
    assert store.files["server.properties"] == _CURRENT_PROPS


async def test_delete_keys_free_root_properties_is_allowed() -> None:
    # The invariant is "no write path changes a platform-managed key", not a ban
    # on the filename: a file carrying none of them is ordinary user data.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _KEYS_FREE_PROPS
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
    )
    assert store.deleted_files == ["server.properties"]


async def test_delete_non_root_properties_is_unguarded() -> None:
    # A same-named file elsewhere in the tree is not the file the server reads.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["backups/server.properties"] = _CURRENT_PROPS
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="backups/server.properties",
    )
    assert store.deleted_files == ["backups/server.properties"]


async def test_delete_root_properties_directory_is_unguarded() -> None:
    # A DIRECTORY named server.properties carries no keys (and is only possible
    # when the real file is absent), so the directory branch passes untouched.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["server.properties"] = []
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
    )
    assert store.deleted_dirs == ["server.properties"]


async def test_rename_root_properties_away_is_refused() -> None:
    # Renaming the file away is a delete as far as the server is concerned.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="server.properties",
            to_path="server.properties.bak",
        )
    assert excinfo.value.key == "enable-rcon"
    assert store.files["server.properties"] == _CURRENT_PROPS
    assert "server.properties.bak" not in store.files


async def test_rename_keys_free_root_properties_away_is_allowed() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _KEYS_FREE_PROPS
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="server.properties",
        to_path="server.properties.bak",
    )
    assert store.files["server.properties.bak"] == _KEYS_FREE_PROPS
    assert "server.properties" not in store.files


async def test_rename_onto_root_properties_publishing_keys_is_refused() -> None:
    # delete-then-rename would otherwise be a complete PUT-guard bypass: the
    # destination is absent (never-clobber 409s an occupied one), so the source
    # bytes are compared against an empty baseline and any platform key in them
    # is an addition.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["staged.properties"] = _CURRENT_PROPS
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="staged.properties",
            to_path="server.properties",
        )
    assert excinfo.value.key == "enable-rcon"
    assert "server.properties" not in store.files
    assert store.files["staged.properties"] == _CURRENT_PROPS


async def test_rename_onto_root_properties_with_keys_free_source_is_allowed() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["staged.properties"] = _KEYS_FREE_PROPS
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="staged.properties",
        to_path="server.properties",
    )
    assert store.files["server.properties"] == _KEYS_FREE_PROPS


async def test_rename_onto_root_properties_over_the_edit_cap_is_too_large() -> None:
    # A legitimate server.properties cannot exceed the PUT cap, so an oversized
    # source is refused (413) rather than compared.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["huge.bin"] = b"x" * (MAX_EDIT_BYTES + 1)
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="huge.bin",
            to_path="server.properties",
        )
    assert "server.properties" not in store.files


async def test_upload_overwriting_root_properties_changing_a_key_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="server.properties",
            content=io.BytesIO(
                _CURRENT_PROPS.replace(b"rcon.port=25575", b"rcon.port=6379")
            ),
            extract=False,
        )
    assert excinfo.value.key == "rcon.port"
    assert store.writes == []


async def test_upload_root_properties_leaving_keys_identical_is_allowed() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    incoming = _CURRENT_PROPS.replace(b"motd=hi", b"motd=bye")
    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path=".",
        filename="server.properties",
        content=io.BytesIO(incoming),
        extract=False,
    )
    assert store.writes == [("server.properties", incoming)]


async def test_upload_extract_offending_properties_member_writes_nothing() -> None:
    # The member is guarded in the pre-write scan, so a refusal leaves the whole
    # archive unwritten (the #269 atomicity posture).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    archive = _zip_bytes(
        {
            "ops.json": b"[]",
            "server.properties": _CURRENT_PROPS.replace(
                b"server-port=25565", b"server-port=25999"
            ),
        }
    )

    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bundle.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert excinfo.value.key == "server-port"
    assert store.writes == []


async def test_upload_extract_into_a_subdir_leaves_the_root_file_unguarded() -> None:
    # Only the root-level file is the one Mojang's server reads; the same member
    # name under a subdirectory is ordinary user data.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    archive = _zip_bytes({"server.properties": b"server-port=25999\n"})

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path="backups",
        filename="bundle.zip",
        content=io.BytesIO(archive),
        extract=True,
    )
    assert store.writes == [("backups/server.properties", b"server-port=25999\n")]


async def test_rollback_root_properties_changing_a_platform_key_is_refused() -> None:
    # A stale version reinstates the port/password the platform has since moved
    # on from, so rollback is a write like any other.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    store.versions["server.properties"] = ["v1"]
    store.version_bytes[("server.properties", "v1")] = _CURRENT_PROPS.replace(
        b"server-port=25565", b"server-port=25999"
    )
    use_case = RollbackFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(PlatformManagedKeyError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            version_id="v1",
        )
    assert excinfo.value.key == "server-port"
    assert store.rollbacks == []


async def test_rollback_root_properties_with_another_rcon_password_is_allowed() -> None:
    # Every start writes a fresh password (issue #4769), so each version retained
    # before the last start holds an older one. At rest that value is dead: the
    # next start replaces it, so it does not block the rollback.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    store.versions["server.properties"] = ["v1"]
    store.version_bytes[("server.properties", "v1")] = _CURRENT_PROPS.replace(
        b"rcon.password=tok", b"rcon.password=older"
    )
    use_case = RollbackFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
        version_id="v1",
    )
    assert store.rollbacks == [("server.properties", "v1")]


async def test_rollback_root_properties_differing_only_in_user_keys_is_allowed() -> (
    None
):
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    store.versions["server.properties"] = ["v1"]
    store.version_bytes[("server.properties", "v1")] = _CURRENT_PROPS.replace(
        b"motd=hi", b"motd=bye"
    )
    use_case = RollbackFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
        version_id="v1",
    )
    assert store.rollbacks == [("server.properties", "v1")]


async def test_upload_oversized_root_properties_is_too_large() -> None:
    # The comparison is a full parse of the whole body, so an upload-sized
    # (512 MiB) body must never reach it: the file the PUT caps at
    # MAX_EDIT_BYTES is capped identically on every other door.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="server.properties",
            content=io.BytesIO(b"x" * (MAX_EDIT_BYTES + 1)),
            extract=False,
        )
    assert store.writes == []


async def test_upload_extract_oversized_properties_member_writes_nothing() -> None:
    # Same cap for an archive member, and in the pre-write scan, so the refusal
    # still leaves the whole archive unwritten (issue #269).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    archive = _zip_bytes(
        {"ops.json": b"[]", "server.properties": b"x" * (MAX_EDIT_BYTES + 1)}
    )

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bundle.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert store.writes == []


async def test_upload_oversized_non_root_properties_is_written() -> None:
    # The cap belongs to the guard, not to uploads: an ordinary file past the
    # EDIT cap (bulk data is what uploads are for) is unaffected, including a
    # same-named file outside the root.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    payload = b"x" * (MAX_EDIT_BYTES + 1)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path="backups",
        filename="server.properties",
        content=io.BytesIO(payload),
        extract=False,
    )
    assert store.files["backups/server.properties"] == payload


# The doors besides the PUT that land bytes on the root server.properties (issue
# #5127). Each lands the store's ``staged.properties`` bytes there: the upload
# and the archive member carry them, the rollback's version holds them, and the
# rename moves that file onto the name.


async def _properties_by_upload(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await UploadFile(uow=uow, file_store=store)(
        community_id=c,
        server_id=s,
        dir_path=".",
        filename="server.properties",
        content=io.BytesIO(store.files["staged.properties"]),
        extract=False,
    )


async def _properties_by_upload_extract(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    archive = _zip_bytes(
        {"ops.json": b"[]", "server.properties": store.files["staged.properties"]}
    )
    await UploadFile(uow=uow, file_store=store)(
        community_id=c,
        server_id=s,
        dir_path=".",
        filename="bundle.zip",
        content=io.BytesIO(archive),
        extract=True,
    )


async def _properties_by_rollback(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    store.versions["server.properties"] = ["v1"]
    store.version_bytes[("server.properties", "v1")] = store.files["staged.properties"]
    await RollbackFile(uow=uow, file_store=store)(
        community_id=c, server_id=s, rel_path="server.properties", version_id="v1"
    )


async def _properties_by_rename(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await RenameFile(uow=uow, file_store=store)(
        community_id=c,
        server_id=s,
        from_path="staged.properties",
        to_path="server.properties",
    )


_PROPERTIES_DOORS = {
    "upload": _properties_by_upload,
    "upload-extract": _properties_by_upload_extract,
    "rollback": _properties_by_rollback,
    "rename": _properties_by_rename,
}


@pytest.mark.parametrize(
    ("past", "refused"),
    [(0, False), (1, True)],
    ids=["a_start_leaves_it_at_4_mib", "a_start_takes_it_a_byte_past_4_mib"],
)
@pytest.mark.parametrize("door", list(_PROPERTIES_DOORS))
async def test_a_root_properties_a_start_would_take_past_4_mib_is_too_large(
    door: str, past: int, refused: bool
) -> None:
    # Each start of a server with a port writes its port and RCON lines, 109
    # bytes on port 25565, both before and after the file's other lines, in
    # place of the file's own lines for those keys (issues #4769, #5050). A file
    # that start would take past the 4 MiB the Worker reads is refused on every
    # door, as the PUT refuses it (#5125), with the working set unchanged.
    # The root name is free: a rename never clobbers, and against that empty
    # baseline the key guard admits a file with no platform key but the
    # password, which it does not compare at rest.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    password = b"rcon.password=pppppp\n"
    keys = b"motd=hi\n" + password
    size = MAX_EDIT_BYTES - (2 * 109 - len(password)) + past
    content = keys + b"#" * (size - len(keys) - 1) + b"\n"
    store = FakeFileStore()
    store.files["staged.properties"] = content
    uow = _stopped_uow(community, server_id, game_port=25565)

    async def _land() -> None:
        await _PROPERTIES_DOORS[door](
            uow, store, CommunityId(community), ServerId(server_id)
        )

    if refused:
        with pytest.raises(FileTooLargeError):
            await _land()
        assert store.files == {"staged.properties": content}
        assert store.writes == []
        assert store.rollbacks == []
    else:
        await _land()
        assert store.files["server.properties"] == content


async def test_delete_a_symlink_named_root_properties_is_refused() -> None:
    # The narrowing of #2429 this guard deliberately accepts: a leaf link IS the
    # file the server reads (it follows it), and its baseline cannot be read, so
    # the removal cannot be shown to leave the platform keys alone. Refusing is
    # the fail-closed answer; the link is still deletable under any other name.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.symlink_leaves.add("server.properties")
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
        )
    assert caught.value.reason == "symlink_refused"
    assert store.deleted_files == []
    assert "server.properties" in store.symlink_leaves


async def test_rollback_unknown_version_of_root_properties_is_not_found() -> None:
    # The guard reads the version BEFORE comparing, so an unknown version stays
    # the 404 the rollback itself would have raised rather than becoming a 422
    # about a key nobody named.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    use_case = RollbackFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(ServerFileNotFoundError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            version_id="v-nope",
        )
    assert store.rollbacks == []


async def test_rollback_to_an_oversized_version_is_too_large() -> None:
    # What makes the route's 413 reachable: the guard compares the retained
    # version's bytes, and the cap applies to them like any other incoming write.
    # A version this large predates the cap every write door now enforces.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _CURRENT_PROPS
    store.versions["server.properties"] = ["v1"]
    store.version_bytes[("server.properties", "v1")] = b"x" * (MAX_EDIT_BYTES + 1)
    use_case = RollbackFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(FileTooLargeError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
            version_id="v1",
        )
    assert store.rollbacks == []


async def test_platform_key_comparison_does_not_block_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The baseline side of the comparison is uncapped by design (an oversized root
    # server.properties must stay deletable, below), and comparing is a full parse
    # of each side -- seconds of CPU once the baseline is large. Running that on
    # the event loop stalls every other request for as long as the file is large
    # (issue #2821), so it must run off it. Pinned by a comparison that blocks
    # until loop-side code releases it: run inline, nothing could release it, and
    # the wait below times out instead.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["server.properties"] = _KEYS_FREE_PROPS
    comparing = threading.Event()
    release = threading.Event()

    def blocking_compare(
        current: bytes,
        incoming: bytes,
        *,
        at_rest: bool,
        seeded: bool,
        written: AbstractSet[str],
    ) -> list[str]:
        comparing.set()
        assert release.wait(timeout=10), "the event loop never ran while comparing"
        return []

    monkeypatch.setattr(
        platform_properties, "changed_platform_managed_keys", blocking_compare
    )
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    task = asyncio.ensure_future(
        use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
        )
    )
    try:
        assert await asyncio.to_thread(comparing.wait, 10), "the comparison never ran"
    finally:
        # Unblock the comparison and retrieve the task's outcome on every path, so
        # a failed assertion above does not leave its exception for the GC to
        # report as "Task exception was never retrieved".
        release.set()
        await task

    assert store.deleted_files == ["server.properties"]


async def test_an_ordinary_save_does_not_wait_for_another_servers_large_comparison(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A crafted 4 MiB server.properties holds its comparison for 30 to 45 s
    # (issue #5143). Another server's ordinary save must not queue behind it.
    # Pinned by server A's comparison blocking until B's save has landed:
    # queued behind A's, B's comparison never runs and the wait times out.
    community_a, server_a = uuid.uuid4(), uuid.uuid4()
    community_b, server_b = uuid.uuid4(), uuid.uuid4()
    writer_a, store_a, _ = _props_writer(
        community=community_a, server_id=server_a, current=_CURRENT_PROPS
    )
    writer_b, store_b, _ = _props_writer(
        community=community_b, server_id=server_b, current=_CURRENT_PROPS
    )
    large = _CURRENT_PROPS + b"#" + b"x" * 32 * 1024 + b"\n"
    ordinary = _CURRENT_PROPS.replace(b"motd=hi", b"motd=bye")
    comparing = threading.Event()
    release = threading.Event()

    def blocking_compare(
        current: bytes,
        incoming: bytes,
        *,
        at_rest: bool,
        seeded: bool,
        written: AbstractSet[str],
    ) -> list[str]:
        if incoming == large:
            comparing.set()
            assert release.wait(timeout=10), "server A's comparison was never released"
        return changed_platform_managed_keys(
            current, incoming, at_rest=at_rest, seeded=seeded, written=written
        )

    monkeypatch.setattr(
        platform_properties, "changed_platform_managed_keys", blocking_compare
    )

    save_a = asyncio.ensure_future(
        writer_a(
            community_id=CommunityId(community_a),
            server_id=ServerId(server_a),
            rel_path="server.properties",
            content=large,
        )
    )
    try:
        assert await asyncio.to_thread(comparing.wait, 10), "A's comparison never ran"
        await asyncio.wait_for(
            writer_b(
                community_id=CommunityId(community_b),
                server_id=ServerId(server_b),
                rel_path="server.properties",
                content=ordinary,
            ),
            5,
        )
    finally:
        # The guard's threads are shared by every test in the process.
        release.set()
        await save_a

    assert store_b.writes == [("server.properties", ordinary)]
    assert store_a.writes == [("server.properties", large)]


@pytest.mark.parametrize(
    "slow_pass",
    [
        pytest.param(1, id="the-dry-run"),
        pytest.param(2, id="the-pass-that-collects-the-entries"),
    ],
)
async def test_extracts_validating_together_leave_the_default_executor_free(
    monkeypatch: pytest.MonkeyPatch, slow_pass: int
) -> None:
    # An extract reads the archive twice before it writes, and a crafted archive
    # that passes the first read costs as much in the second. Both run on the
    # archive-validation pool (issue #3843): on the default executor, a few
    # extracts validating for minutes would take every worker from the fs
    # Storage calls, the sweep and everything else that runs there.
    in_flight = InFlight()
    passes: dict[int, int] = {}
    counting = threading.Lock()

    def entries(
        filename: str,
        content: BinaryIO,
        *,
        max_bytes: int,
        max_entries: int,
        out: IO[bytes] | None = None,
    ) -> Iterator[tuple[str, int]]:
        with counting:
            passes[id(content)] = passes.get(id(content), 0) + 1
            this_pass = passes[id(content)]
        if this_pass == slow_pass:
            in_flight.block()
        content.seek(0)
        data = content.read()
        if out is not None:
            out.write(data)
        return iter([("a.txt", len(data))])

    monkeypatch.setattr(files, "_archive_entries", entries)
    stores = [FakeFileStore() for _ in range(IN_FLIGHT)]
    extracts = []
    for n, store in enumerate(stores):
        community, server_id = uuid.uuid4(), uuid.uuid4()
        use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
        extracts.append(
            asyncio.ensure_future(
                use_case(
                    community_id=CommunityId(community),
                    server_id=ServerId(server_id),
                    dir_path=".",
                    filename="pack.zip",
                    content=io.BytesIO(f"archive {n}".encode()),
                    extract=True,
                )
            )
        )
    try:
        await assert_default_executor_free(in_flight)
    finally:
        await asyncio.gather(*extracts)

    assert [store.files["a.txt"] for store in stores] == [
        f"archive {n}".encode() for n in range(IN_FLIGHT)
    ]


async def test_delete_root_properties_over_the_edit_cap_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the INCOMING side is capped. Capping the baseline too would leave a
    # root server.properties larger than MAX_EDIT_BYTES -- which a restore or an
    # import can still republish -- undeletable through the API (issue #2821), so
    # an oversized baseline is compared, not refused. The comparison is stubbed
    # because the real one over 4 MiB still takes ~2 s; what this pins is that the
    # oversized baseline reaches it at all.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    oversized = b"motd=hi\n" * (MAX_EDIT_BYTES // 8) + b"x"
    store.files["server.properties"] = oversized
    compared: list[tuple[bytes, bytes]] = []

    def record_compare(
        current: bytes,
        incoming: bytes,
        *,
        at_rest: bool,
        seeded: bool,
        written: AbstractSet[str],
    ) -> list[str]:
        compared.append((current, incoming))
        return []

    monkeypatch.setattr(
        platform_properties, "changed_platform_managed_keys", record_compare
    )
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="server.properties",
    )

    assert compared == [(oversized, b"")]
    assert store.deleted_files == ["server.properties"]


# --- no directory at the root server.properties path (issue #2812) ---------
#
# The key guards above compare BYTES, which is why they let a directory through:
# a directory carries no keys and a baseline read of one raises. But a directory
# standing at the root ``server.properties`` path is precisely what the later
# platform-managed writes cannot survive -- the port rewrite finds a directory
# where it must publish a file. The two doors this change closes --
# ``make_dir`` and a directory rename's destination -- refuse it by path, before
# any Storage call. Both create the destination's missing parents, so a path
# UNDER the guarded name puts a directory there just as surely.


async def test_mkdir_at_root_properties_path_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties",
        )
    assert caught.value.reason == "platform_managed_path"
    assert store.made_dirs == []


async def test_mkdir_under_root_properties_path_is_refused() -> None:
    # make_dir creates missing parents, so this materializes a directory at the
    # guarded path itself.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties/logs",
        )
    assert caught.value.reason == "platform_managed_path"
    assert store.made_dirs == []


async def test_mkdir_of_a_non_root_properties_path_is_allowed() -> None:
    # A same-named path elsewhere in the tree is ordinary user data, exactly as
    # the key guards treat it.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path="backups/server.properties",
    )
    assert store.made_dirs == ["backups/server.properties"]


async def test_rename_dir_onto_root_properties_path_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["staged"] = []
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="staged",
            to_path="server.properties",
        )
    assert caught.value.reason == "platform_managed_path"
    assert store.renamed_dirs == []


async def test_rename_dir_under_root_properties_path_is_refused() -> None:
    # rename_dir creates the destination's missing parents (#2433), so this too
    # leaves a directory at the guarded path.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["staged"] = []
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="staged",
            to_path="server.properties/staged",
        )
    assert caught.value.reason == "platform_managed_path"
    assert store.renamed_dirs == []


async def test_rename_root_properties_directory_away_is_allowed() -> None:
    # The cleanup path stays open: a directory already standing at the name is
    # movable away, the same posture the delete guard takes (#2809).
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["server.properties"] = []
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path="server.properties",
        to_path="stale.properties",
    )
    assert store.renamed_dirs == [("server.properties", "stale.properties")]


# --- the file-side doors to the same directory (issue #2846) ---------------
#
# Every write door creates its destination's missing parents, so a write UNDER
# the root ``server.properties`` name leaves a DIRECTORY at the name just as
# surely as a make-dir on it does -- and the key guards still cannot see it (a
# directory carries no keys). Each door is refused by the destination's PARENT,
# which is the directory the write would materialize, so writing the file
# ITSELF stays open and only the nested shape is refused.


async def test_write_under_root_properties_path_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = WriteFile(
        uow=_stopped_uow(community, server_id),
        control_plane=FakeControlPlane(),
        file_store=store,
    )

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path="server.properties/notes.txt",
            content=b"x",
        )
    assert caught.value.reason == "platform_managed_path"
    assert store.writes == []


async def test_rename_file_onto_a_path_under_root_properties_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["ops.json"] = b"[]"
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="ops.json",
            to_path="server.properties/ops.json",
        )
    assert caught.value.reason == "platform_managed_path"
    assert store.files == {"ops.json": b"[]"}


async def test_upload_extract_member_under_root_properties_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    archive = _zip_bytes({"ops.json": b"[]", "server.properties/notes.txt": b"X"})

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bundle.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert caught.value.reason == "platform_managed_path"
    # Scanned before the write pass, so the whole archive is refused with
    # nothing written (the #269 atomicity posture).
    assert store.writes == []


async def test_upload_into_a_path_under_root_properties_is_refused() -> None:
    # The same door without an archive: the upload target directory IS the
    # guarded name, so the plain write creates a directory there.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path="server.properties",
            filename="notes.txt",
            content=io.BytesIO(b"X"),
            extract=False,
        )
    assert caught.value.reason == "platform_managed_path"
    assert store.writes == []


async def test_upload_extract_member_under_a_nested_properties_dir_is_allowed() -> None:
    # Only the ROOT name is guarded, so the check is on the joined target, not on
    # the member name: the same member extracted into a subdirectory is ordinary
    # user data.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    archive = _zip_bytes({"server.properties/notes.txt": b"X"})

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path="backups",
        filename="bundle.zip",
        content=io.BytesIO(archive),
        extract=True,
    )
    assert store.writes == [("backups/server.properties/notes.txt", b"X")]


# --- the generation marker's name is reserved at the root (issue #3433) -----
#
# ``.mcsd_generation`` is the Worker's generation marker. The Worker stamps it at
# the working-set root on every hydrate and leaves every root entry carrying that
# prefix out of a snapshot, so an operator entry there is lost at best and, as a
# directory, fails the marker write and with it every hydrate and start. Every
# creation door refuses a destination whose FIRST component carries the prefix,
# at rest and running alike, with 422 ``reserved_name``; a same-named entry
# deeper in the tree is ordinary user data. Reads, deletes and a rename AWAY
# stay open: they are how an operator clears an entry planted before the guard.

_MARKER = ".mcsd_generation"


@pytest.mark.parametrize(
    "rel_path", [_MARKER, f"{_MARKER}/stray", f"./{_MARKER}", f"{_MARKER}-1234"]
)
async def test_mkdir_at_the_reserved_marker_name_is_refused(rel_path: str) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=rel_path,
        )
    assert caught.value.reason == "reserved_name"
    assert store.made_dirs == []


async def test_mkdir_of_a_nested_marker_name_is_allowed() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = MakeDir(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=f"world/{_MARKER}",
    )
    assert store.made_dirs == [f"world/{_MARKER}"]


@pytest.mark.parametrize("rel_path", [_MARKER, f"{_MARKER}/notes.txt"])
async def test_write_at_the_reserved_marker_name_is_refused(rel_path: str) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = WriteFile(
        uow=_stopped_uow(community, server_id),
        control_plane=FakeControlPlane(),
        file_store=store,
    )

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=rel_path,
            content=b"999",
        )
    assert caught.value.reason == "reserved_name"
    assert store.writes == []


async def test_running_write_at_the_reserved_marker_name_is_refused() -> None:
    # On a running server the write lands in the live working set, where it would
    # overwrite the Worker's own marker and misstate the generation it holds.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    cp = FakeControlPlane()
    use_case = WriteFile(
        uow=_running_uow(community, server_id), control_plane=cp, file_store=store
    )

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=_MARKER,
            content=b"999",
        )
    assert caught.value.reason == "reserved_name"
    assert cp.dispatched == []


@pytest.mark.parametrize(
    ("dir_path", "filename"), [(".", _MARKER), (_MARKER, "notes.txt")]
)
async def test_upload_at_the_reserved_marker_name_is_refused(
    dir_path: str, filename: str
) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=dir_path,
            filename=filename,
            content=io.BytesIO(b"X"),
            extract=False,
        )
    assert caught.value.reason == "reserved_name"
    assert store.writes == []


@pytest.mark.parametrize("member", [_MARKER, f"{_MARKER}/stray.txt"])
async def test_upload_extract_member_at_the_reserved_marker_name_is_refused(
    member: str,
) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    archive = _zip_bytes({"ops.json": b"[]", member: b"X"})

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            dir_path=".",
            filename="bundle.zip",
            content=io.BytesIO(archive),
            extract=True,
        )
    assert caught.value.reason == "reserved_name"
    # Refused in the pre-write scan, so nothing of the archive is written.
    assert store.writes == []


async def test_upload_extract_of_a_nested_marker_name_is_allowed() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    use_case = UploadFile(uow=_stopped_uow(community, server_id), file_store=store)
    archive = _zip_bytes({f"{_MARKER}/stray.txt": b"X"})

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        dir_path="world",
        filename="bundle.zip",
        content=io.BytesIO(archive),
        extract=True,
    )
    assert store.writes == [(f"world/{_MARKER}/stray.txt", b"X")]


@pytest.mark.parametrize("to_path", [_MARKER, f"{_MARKER}/ops.json"])
async def test_rename_file_onto_the_reserved_marker_name_is_refused(
    to_path: str,
) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files["ops.json"] = b"[]"
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="ops.json",
            to_path=to_path,
        )
    assert caught.value.reason == "reserved_name"
    assert store.files == {"ops.json": b"[]"}


async def test_rename_dir_onto_the_reserved_marker_name_is_refused() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs["staged"] = []
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            from_path="staged",
            to_path=_MARKER,
        )
    assert caught.value.reason == "reserved_name"
    assert store.renamed_dirs == []


async def test_rename_a_marker_named_dir_away_is_allowed() -> None:
    # The recovery path for an entry planted before the guard stays open.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs[_MARKER] = []
    use_case = RenameFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        from_path=_MARKER,
        to_path="recovered",
    )
    assert store.renamed_dirs == [(_MARKER, "recovered")]


async def test_delete_a_marker_named_dir_at_rest_is_allowed() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.dirs[_MARKER] = []
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=_MARKER,
    )
    assert store.deleted_dirs == [_MARKER]


async def test_delete_a_marker_named_file_at_rest_is_allowed() -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.files[_MARKER] = b"7"
    use_case = DeleteFile(uow=_stopped_uow(community, server_id), file_store=store)

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        rel_path=_MARKER,
    )
    assert store.deleted_files == [_MARKER]


@pytest.mark.parametrize("rel_path", [_MARKER, f"{_MARKER}/stray.txt"])
async def test_rollback_to_a_legacy_version_at_the_reserved_marker_name_is_refused(
    rel_path: str,
) -> None:
    # A version retained before the guard existed would republish the reserved
    # entry -- the child path recreating the directory on the way.
    community, server_id = uuid.uuid4(), uuid.uuid4()
    store = FakeFileStore()
    store.versions[rel_path] = ["v1"]
    store.version_bytes[(rel_path, "v1")] = b"legacy"
    use_case = RollbackFile(uow=_stopped_uow(community, server_id), file_store=store)

    with pytest.raises(InvalidFilePathError) as caught:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            rel_path=rel_path,
            version_id="v1",
        )
    assert caught.value.reason == "reserved_name"
    assert store.rollbacks == []


# --- a server at rest that a Worker still holds (issue #3998) ---------------
#
# A stop keeps its Worker assigned until the final snapshot settles, and that
# snapshot publishes over the store: an at-rest write made while the row is still
# assigned is overwritten (the #1703 exemption lets the assigned Worker through).
# Every at-rest write door therefore refuses an assigned row ``server_assigned``
# and writes nothing, in each observed state the row reads at rest.

_AT_REST_OBSERVED = [
    ObservedState.STOPPED,
    ObservedState.CRASHED,
    ObservedState.UNKNOWN,
]

_FileDoor = Callable[
    [FakeUnitOfWork, FakeFileStore, CommunityId, ServerId], Awaitable[None]
]


async def _door_write(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await WriteFile(uow=uow, control_plane=FakeControlPlane(), file_store=store)(
        community_id=c, server_id=s, rel_path="ops.json", content=b"[1]"
    )


async def _door_rollback(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await RollbackFile(uow=uow, file_store=store)(
        community_id=c, server_id=s, rel_path="ops.json", version_id="v1"
    )


async def _door_upload(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await UploadFile(uow=uow, file_store=store)(
        community_id=c,
        server_id=s,
        dir_path=".",
        filename="notes.txt",
        content=io.BytesIO(b"x"),
        extract=False,
    )


async def _door_upload_extract(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await UploadFile(uow=uow, file_store=store)(
        community_id=c,
        server_id=s,
        dir_path=".",
        filename="pack.zip",
        content=io.BytesIO(_zip_bytes({"notes.txt": b"x"})),
        extract=True,
    )


async def _door_delete(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await DeleteFile(uow=uow, file_store=store)(
        community_id=c, server_id=s, rel_path="ops.json"
    )


async def _door_make_dir(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await MakeDir(uow=uow, file_store=store)(
        community_id=c, server_id=s, rel_path="datapacks"
    )


async def _door_rename(
    uow: FakeUnitOfWork, store: FakeFileStore, c: CommunityId, s: ServerId
) -> None:
    await RenameFile(uow=uow, file_store=store)(
        community_id=c, server_id=s, from_path="ops.json", to_path="ops-old.json"
    )


_FILE_DOORS: dict[str, _FileDoor] = {
    "write": _door_write,
    "rollback": _door_rollback,
    "upload": _door_upload,
    "upload-extract": _door_upload_extract,
    "delete": _door_delete,
    "make-dir": _door_make_dir,
    "rename": _door_rename,
}


@pytest.mark.parametrize("observed", _AT_REST_OBSERVED)
@pytest.mark.parametrize("door", list(_FILE_DOORS))
async def test_an_at_rest_file_door_refuses_a_server_a_worker_still_holds(
    door: str, observed: ObservedState
) -> None:
    community, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    _seed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=observed,
            worker=uuid.uuid4(),
        ),
    )
    store = FakeFileStore()
    store.files["ops.json"] = b"[]"
    store.versions["ops.json"] = ["v1"]
    store.version_bytes[("ops.json", "v1")] = b"[0]"

    with pytest.raises(ServerAssignedError):
        await _FILE_DOORS[door](uow, store, CommunityId(community), ServerId(server_id))

    assert store.files == {"ops.json": b"[]"}
    assert store.writes == []
    assert store.retained == []
    assert store.rollbacks == []
    assert store.deleted_files == []
    assert store.deleted_dirs == []
    assert store.renamed_dirs == []
    assert store.made_dirs == []
