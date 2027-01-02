"""In-memory fakes for the servers Ports used by the use-case tests.

Keeps the use cases under test against fakes (no database), per TESTING.md
Section 4. The fake UnitOfWork shares its repositories across nested ``async
with`` blocks and tracks commits.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, BinaryIO

from sqlalchemy.exc import IntegrityError

from mc_server_dashboard_api.core.adapters.database import is_transient_database_error
from mc_server_dashboard_api.fleet.domain.control_plane import EXPIRY_MARGIN_SECONDS
from mc_server_dashboard_api.servers.adapters.file_store import (
    _left_out_of_export,
    _rel_path,
)
from mc_server_dashboard_api.servers.application.stop_intents import StopIntentCounter
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupStatistics,
)
from mc_server_dashboard_api.servers.domain.backup_repository import (
    BackupRepository,
)
from mc_server_dashboard_api.servers.domain.backup_store import (
    BackupArchiveStore,
    SnapshotScan,
    StoredArchive,
    StoredServer,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import BedrockTunnelSync
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFileMatch,
    CatalogProject,
    CatalogProvider,
    CatalogSearchResponse,
    CatalogSearchResult,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.committed_resources import (
    CommittedResources,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    ControlPlane,
    FileEdit,
    NoWorkerState,
    PinnedWorkerState,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupCorruptError,
    BackupNotFoundError,
    BackupStorageUnavailableError,
    BackupUnreadableError,
    FileTooLargeError,
    GroupNameAlreadyExistsError,
    GroupNotFoundError,
    InvalidFilePathError,
    LifecycleLockLostError,
    PluginAlreadyExistsError,
    PluginCacheBlobNotFoundError,
    ResourcePackInUseError,
    ResourcePackNotFoundError,
    ServerFileNotFoundError,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    ArchiveTally,
    ExportEntry,
    FileEntry,
    FileEntryKind,
    FileStore,
    FileVersion,
    StreamedContent,
    SubtreeExtent,
    VersionOrigin,
)
from mc_server_dashboard_api.servers.domain.game_session import GameSession
from mc_server_dashboard_api.servers.domain.game_session_repository import (
    GameSessionRepository,
)
from mc_server_dashboard_api.servers.domain.group_repository import GroupRepository
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    PendingGroupSync,
    PlayerGroup,
    UnpublishedGroupFile,
)
from mc_server_dashboard_api.servers.domain.jar_provisioner import (
    JarProvisioner,
    JarProvisioningError,
    ProvisionedJar,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
)
from mc_server_dashboard_api.servers.domain.memory_limit import (
    effective_memory_limit_mb,
)
from mc_server_dashboard_api.servers.domain.notifier import ServerNotifier
from mc_server_dashboard_api.servers.domain.plugin import (
    CATALOG_SOURCES,
    PluginId,
    PluginSource,
    ServerPlugin,
    has_enabled_geyser,
    row_before_change,
    strip_disabled_suffix,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import (
    CacheEntry,
    PluginCacheStore,
)
from mc_server_dashboard_api.servers.domain.plugin_repository import (
    CatalogProvenance,
    PluginRepository,
)
from mc_server_dashboard_api.servers.domain.repositories import (
    ServerRepository,
)
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackAssignment,
    ResourcePackId,
)
from mc_server_dashboard_api.servers.domain.resource_pack_repository import (
    ResourcePackRepository,
)
from mc_server_dashboard_api.servers.domain.resource_pack_store import (
    ResourcePackStore,
    StoredBlob,
)
from mc_server_dashboard_api.servers.domain.rowless_archive_repository import (
    RowlessArchiveRepository,
)
from mc_server_dashboard_api.servers.domain.schedule import (
    Schedule,
    ScheduleAction,
    ScheduleId,
    ScheduleRun,
    ScheduleRunOutcome,
)
from mc_server_dashboard_api.servers.domain.schedule_repository import (
    ScheduleRef,
    ScheduleRepository,
    ScheduleRunRepository,
)
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
    StoreStamp,
    may_skip_hydrate,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    JAR_DELIVERED_CONFIG_FIELD,
    SYSTEM_JAR_CONFIG_FIELDS,
    CommunityId,
    CrashReason,
    DesiredState,
    FinalSnapshotFailure,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
    WorkingSetCondition,
    bound_status_detail,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    UnknownVersionError,
    UnsupportedServerTypeError,
    VersionValidator,
)


class FakeJarProvisioner(JarProvisioner):
    """Start-path JAR provisioning double.

    Returns a fixed content key by default; pass ``fail=True`` to raise
    :class:`JarProvisioningError` (the download/verify-failure path). Records each
    ensure call so a test can assert it ran before placement.
    """

    def __init__(
        self,
        *,
        key: str = "f" * 64,
        source: str | None = "sha256:" + "f" * 64,
        fail: bool = False,
    ) -> None:
        self._key = key
        self._source = source
        self._fail = fail
        self.calls: list[tuple[str, str, str | None, str | None]] = []

    async def ensure(
        self,
        *,
        server_type: str,
        version: str,
        known_key: str | None,
        known_source: str | None = None,
    ) -> ProvisionedJar:
        self.calls.append((server_type, version, known_key, known_source))
        if self._fail:
            raise JarProvisioningError("forced provisioning failure")
        return ProvisionedJar(key=self._key, source=self._source)


class FakeStoreGenerationReader(StoreGenerationReader):
    """Authoritative store-generation seam double for the skip-hydrate decision.

    Returns a fixed generation for every server (default 0, the "no snapshot
    published" case). Pass ``generation`` to pin a non-zero authoritative store
    generation so a test can drive the reconciler's
    ``held >= store`` comparison. The stamp names no publisher.
    """

    def __init__(self, *, generation: int = 0) -> None:
        self._generation = generation

    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        return StoreStamp(self._generation)

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        return True


class FakeVersionValidator(VersionValidator):
    """Catalog seam double for create tests.

    Accepts any ``(server_type, version)`` by default; pass ``offered`` to restrict
    the accepted versions per type, or ``unsupported`` to mark a type unsupported
    (the forge case). Anything outside the offered set raises the matching domain
    error, mirroring the real catalog-backed adapter.
    """

    def __init__(
        self,
        *,
        offered: dict[str, set[str]] | None = None,
        unsupported: set[str] | None = None,
    ) -> None:
        self._offered = offered
        self._unsupported = unsupported or set()
        self.calls: list[tuple[str, str]] = []

    async def validate(self, *, server_type: str, version: str) -> None:
        self.calls.append((server_type, version))
        if server_type in self._unsupported:
            raise UnsupportedServerTypeError(server_type)
        if self._offered is None:
            return
        if version not in self._offered.get(server_type, set()):
            raise UnknownVersionError(f"{server_type} {version}")


def _canonical(rel_path: str) -> str:
    """``rel_path`` as production keys it, through the adapter's own gate.

    ``StorageFileStoreAdapter`` builds a ``RelPath`` from the raw string before every
    Storage call, through its ``_rel_path``: ``.`` components and redundant separators
    are normalised away (``""``, ``"."`` and ``"./"`` are all the root, ``"./world"``,
    ``"world/"`` and ``"world//"`` all ``world``) and a traversal is refused as
    :class:`InvalidFilePathError` before Storage is reached. This calls that function
    rather than restating it, so the fake cannot drift from the rule.
    """

    return _rel_path(rel_path).value


def _by_canonical(
    names: Iterable[str], *, container: str, holds: str
) -> dict[str, str]:
    """Each seeded name, keyed by the canonical path it names.

    The membership question and the entry to act on are not the same thing: a
    seed is typed by hand and may be an alias of the name a caller uses, so a
    lookup decides on the canonical path while a mutation reaches the entry that
    EXISTS (``files["./notes.txt"]`` is the file a delete removes) -- the way
    production acts on the one dirent every spelling resolves to.

    Two spellings of one path in a container are a seeding mistake, and are refused:
    production holds one entry at a canonical path, and a pick would answer out of a
    dict's insertion order or a set's hash order.
    """

    index: dict[str, str] = {}
    for name in names:
        path = _canonical(name)
        if path in index:
            raise AssertionError(
                f"{container} seeded under two spellings of one path: "
                f"{sorted([index[path], name])!r} both name {path!r}, which has ONE "
                f"{holds} at the real seam -- seed it under a single spelling"
            )
        index[path] = name
    return index


class FakeFileStore(FileStore):
    """In-memory authoritative-copy file store keyed by rel_path.

    Backs the create-seeding tests: ``write_file`` records each seed write so a
    test can assert what landed in the initial working set, and ``read_file``
    serves it back (404 → :class:`ServerFileNotFoundError` for an unseeded path),
    which is also what ``delete_file`` refuses such a path with.

    Every path decision is made on the canonical path production decides it on,
    both the caller's and the seeded keys': an alias answers what
    its canonical path answers, a traversal is :class:`InvalidFilePathError`, and
    anything this fake writes lands under the canonical key -- or on the entry
    already seeded there. See :func:`_canonical` and :func:`_by_canonical`.

    Directories exist here as they do at the real seam: a listing
    describes the parent of a nested seed as ``is_dir=True``, and ``make_dir``
    records an empty one in :attr:`dirs` so a later ``list_dir`` / ``path_exists``
    observes it. ``delete_dir`` and ``rename_dir`` carry that record along with the
    files in the subtree they act on, so a created directory stops being observable
    once it is deleted and moves with its parent when it is renamed.
    ``download_dir`` and ``export_dir`` refuse a directory that same membership does
    not describe, and both zip the subtree it names, member for member
    as production writes it.
    """

    def __init__(self, *, fail_write: bool = False, seed_eula: bool = False) -> None:
        self.files: dict[str, bytes] = {}
        # Directories created through ``make_dir``. A directory a seeded file sits under
        # needs no record: the file path implies it, as the object backend's key prefix
        # does.
        self.dirs: set[str] = set()
        if seed_eula:
            self.files["eula.txt"] = b"eula=true\n"
        self.writes: list[tuple[str, bytes]] = []
        # Ordered log of the at-rest Storage operations, in the same shape
        # FakeLifecycleLock records: aliasing this onto a lock's ``events`` puts both
        # fakes on one timeline, so a test can assert the mutation (or the at-rest
        # resolve read a no-op op reduces to) happened strictly between acquire and
        # release. Appended at method entry, never reassigned, so an aliased list is
        # only ever mutated.
        self.events: list[tuple[ServerId, str]] = []
        # The origin each capturing call was handed, in call order:
        # write_file, delete_file, rollback and record_origin.
        self.origins: list[VersionOrigin | None] = []
        # The path of each file whose prior content write_file or delete_file kept
        # as a version, in call order.
        self.kept_versions: list[str] = []
        # When set, write_file raises to exercise the create seed-failure path:
        # the committed row stays, surfaced as a mapped 503.
        self._fail_write = fail_write

    def _files(self) -> dict[str, str]:
        """The seeded files, keyed by canonical path (see :func:`_by_canonical`)."""

        return _by_canonical(self.files, container="files", holds="file")

    def _dirs(self) -> dict[str, str]:
        """The created directories, keyed by canonical path."""

        return _by_canonical(self.dirs, container="dirs", holds="directory")

    def validate_rel_path(self, rel_path: str) -> str:
        # The adapter's pre-rejection IS the ``RelPath`` construction every other
        # method makes, so it refuses exactly what they refuse.
        return _canonical(rel_path)

    async def read_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        key = self._files().get(_canonical(rel_path))
        if key is None:
            raise ServerFileNotFoundError(str(server_id.value))
        if max_bytes is not None and len(self.files[key]) > max_bytes:
            raise FileTooLargeError(rel_path)
        return self.files[key]

    def open_file_stream(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        async def _gen() -> AsyncIterator[bytes]:
            # Inside the generator, as the adapter builds its ``RelPath``: nothing is
            # decided until the caller pulls the first chunk.
            key = self._files().get(_canonical(rel_path))
            if key is None:
                raise ServerFileNotFoundError(str(server_id.value))
            yield self.files[key]

        return _gen()

    async def list_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileEntry]:
        self.events.append((server_id, "list-dir"))
        path = _canonical(rel_path)
        prefix = "" if path == "." else path + "/"
        members = {
            member: self.files[key]
            for member, key in self._files().items()
            if member.startswith(prefix)
        }
        # A created directory is a member of a prefix exactly as a file is: the object
        # backend anchors it with a real ``<dir>/.dir`` object. The slash makes ``d`` a
        # member of ``d/``, so an empty created directory lists, empty, rather than
        # missing below, and a member of every prefix above it.
        dir_members = sorted(
            d + "/" for d in self._dirs() if (d + "/").startswith(prefix)
        )
        # A non-root path nothing sits under is a MISS at the real seam, never an empty
        # listing: gone, a plain file, or reached through one all raise NotFoundError,
        # which StorageFileStoreAdapter surfaces as ServerFileNotFoundError. The ROOT is
        # the exemption and still lists, empty included, as in
        # ``_FsWorkingSetView.list_dir`` and ``_ObjectWorkingSetView.list_dir``. The
        # top-level bodies also list ``[]`` for every path of an UNPUBLISHED server,
        # which is not modelled here: this fake has no unpublished state, its seeded
        # files ARE the published working set.
        if prefix and not members and not dir_members:
            raise ServerFileNotFoundError(str(server_id.value))
        seen: set[str] = set()
        entries: list[FileEntry] = []
        for path, content in members.items():
            rest = path[len(prefix) :]
            # A nested file is not a child of this level; the directory it sits
            # under is, and both backends describe that one as a directory
            # with size 0 (fs lstats it in ``_list_entries``, the object backend
            # collapses the shared key prefix in ``_entries_at_level``).
            entry = (
                FileEntry(
                    name=rest.split("/", 1)[0], kind=FileEntryKind.DIRECTORY, size=0
                )
                if "/" in rest
                else FileEntry(name=rest, kind=FileEntryKind.FILE, size=len(content))
            )
            if entry.name not in seen:
                seen.add(entry.name)
                entries.append(entry)
        for path in dir_members:
            rest = path[len(prefix) :]
            # Empty for the directory being listed itself, which is not its own
            # child -- the object backend drops the same member by filtering the
            # ``.dir`` marker out of the level.
            if not rest:
                continue
            name = rest.split("/", 1)[0]
            if name not in seen:
                seen.add(name)
                entries.append(
                    FileEntry(name=name, kind=FileEntryKind.DIRECTORY, size=0)
                )
        return entries

    async def path_exists(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> bool:
        # A name is occupied by a seeded file, by a directory some seeded file
        # sits under, or by a created directory -- itself or an ancestor of one,
        # which is the same ``d + "/"`` membership the listing uses. The root is
        # always there.
        path = _canonical(rel_path)
        if path == ".":
            return True
        prefix = path + "/"
        files = self._files()
        return (
            path in files
            or any(member.startswith(prefix) for member in files)
            or any((d + "/").startswith(prefix) for d in self._dirs())
        )

    async def write_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes | BinaryIO,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        self.events.append((server_id, "write-file"))
        self.origins.append(origin)
        if not isinstance(content, bytes):
            # Off the loop, as both Storage adapters read a file.
            content = await asyncio.to_thread(content.read)
        path = _canonical(rel_path)
        if path == ".":
            # The root names a directory, not a file: both backends refuse it with
            # ``PathTraversalError`` ahead of any write, which the
            # adapter surfaces as ``InvalidFilePathError``. Storing it would hold a
            # file named ``.``.
            raise InvalidFilePathError(rel_path)
        if self._fail_write:
            raise RuntimeError("forced storage write failure")
        if keep_version and path in self._files():
            self.kept_versions.append(path)
        # Onto the seeded entry when one exists, under the canonical path when
        # none does -- never beside it under the caller's spelling.
        self.files[self._files().get(path, path)] = content
        self.writes.append((rel_path, content))

    async def retain_if_changed(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
    ) -> str | None:
        # A held file stands for a capture: its one version, under a fixed id.
        key = self._files().get(_canonical(rel_path))
        return None if key is None else "00000000000000000001-deadbeef"

    async def record_origin(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin,
    ) -> None:
        _canonical(rel_path)
        self.origins.append(origin)

    async def delete_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        self.events.append((server_id, "delete-file"))
        self.origins.append(origin)
        # A path the fake does not hold is a MISS, never a silent no-op: fs's
        # ``_existing_file`` gate and the object backend's ``head_object`` probe each
        # raise ``NotFoundError``, which ``StorageFileStoreAdapter`` surfaces as
        # ``ServerFileNotFoundError``. Exact membership, as ``read_file`` uses: a
        # DIRECTORY at the name holds no file either.
        key = self._files().get(_canonical(rel_path))
        if key is None:
            raise ServerFileNotFoundError(str(server_id.value))
        if keep_version:
            self.kept_versions.append(_canonical(rel_path))
        del self.files[key]

    def _existing_subtree(
        self, path: str, server_id: ServerId
    ) -> tuple[str, dict[str, str], dict[str, str]]:
        """The prefix ``path`` names, plus every file and directory inside it.

        The whole-subtree half of ``delete_dir`` / ``rename_dir``, and the gate both
        dir-zip streams open with. Both backends act on the PREFIX rather than on one
        entry -- fs through ``shutil.rmtree`` / ``os.rename`` of the resolved directory,
        the object backend by looping over ``list_objects(<prefix>)``, whose keys
        include the nested ``.dir`` markers -- so the seeded files under it and the
        ``make_dir`` records inside it travel together.

        A path nothing sits under is a MISS, never an empty subtree: fs's
        ``_existing_dir`` gate and the object backend's empty prefix listing both
        raise ``NotFoundError``, which ``StorageFileStoreAdapter`` surfaces as
        ``ServerFileNotFoundError`` -- the error both port docstrings name. This is
        the same membership ``list_dir`` refuses on, root exemption included, so a
        plain FILE at the name misses here too (nothing sits under ``<name>/``) and
        the ROOT never misses.

        ``path`` is already canonical: each caller builds it where the adapter
        builds its ``RelPath``, which for ``rename_dir`` is ahead of the
        destination's. The members come back keyed by canonical path, each mapped
        to the key it is seeded under (:func:`_by_canonical`), so a caller walks the
        tree production holds and acts on the entries that exist.
        """

        prefix = "" if path == "." else path + "/"
        files = {
            member: key
            for member, key in self._files().items()
            if member.startswith(prefix)
        }
        dirs = {
            d: key for d, key in self._dirs().items() if (d + "/").startswith(prefix)
        }
        if prefix and not files and not dirs:
            raise ServerFileNotFoundError(str(server_id.value))
        return prefix, files, dirs

    async def delete_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        self.events.append((server_id, "delete-dir"))
        _, files, dirs = self._existing_subtree(_canonical(rel_path), server_id)
        for key in files.values():
            del self.files[key]
        self.dirs -= set(dirs.values())

    async def rename_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        self.events.append((server_id, "rename-file"))
        # The adapter builds a ``RelPath`` for BOTH paths as the arguments of one
        # Storage call, so an unusable destination is refused ahead of the
        # missing-source miss.
        source = _canonical(from_path)
        destination = _canonical(to_path)
        files = self._files()
        key = files.get(source)
        if key is None:
            raise ServerFileNotFoundError(str(server_id.value))
        # Landing on the seeded spelling of the destination, as ``write_file``
        # does, keeps two spellings of one path out of ``files``.
        self.files[files.get(destination, destination)] = self.files.pop(key)

    async def rename_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        self.events.append((server_id, "rename-dir"))
        # Both paths canonical before the source is looked for, in the order the
        # adapter builds them, as ``rename_file`` does.
        source = _canonical(from_path)
        destination = _canonical(to_path)
        prefix, files, dirs = self._existing_subtree(source, server_id)
        to_prefix = "" if destination == "." else destination + "/"
        # Re-key rather than copy: neither backend leaves anything behind at the
        # source (fs renames the dirent, the object backend deletes every key it
        # copied), so the old path is a miss afterwards exactly as ``list_dir``
        # already reports one.
        #
        # A destination that ALREADY EXISTS is not modelled: both backends refuse it
        # (``FileAlreadyExistsError``), but ``RenameFile`` 409s an occupied destination
        # from its own ``path_exists`` probe before dispatching here.
        for path, key in files.items():
            self.files[to_prefix + path[len(prefix) :]] = self.files.pop(key)
        for recorded, key in dirs.items():
            self.dirs.discard(key)
            self.dirs.add((to_prefix + (recorded + "/")[len(prefix) :]).rstrip("/"))

    async def subtree_extent(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_depth: int,
    ) -> SubtreeExtent:
        # Every seeded file and created directory below the path, measured as a
        # path below it no further than ``max_depth`` components, the way the
        # object backend measures its keys.
        path = _canonical(rel_path)
        prefix = "" if path == "." else path + "/"
        below = [m[len(prefix) :] for m in self._files() if m.startswith(prefix)]
        made = [d[len(prefix) :] for d in self._dirs() if d.startswith(prefix)]
        if path != "." and not below and not made and path not in self._dirs():
            raise ServerFileNotFoundError(str(server_id.value))
        depth = max(
            [m.count("/") for m in below] + [d.count("/") + 1 for d in made],
            default=0,
        )
        return SubtreeExtent(
            depth=min(depth, max_depth),
            longest=max(
                (
                    len("/".join(m.split("/")[:max_depth]).encode())
                    for m in below + made
                ),
                default=0,
            ),
        )

    async def make_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        self.events.append((server_id, "make-dir"))
        path = _canonical(rel_path)
        if path == ".":
            # The root is already there and neither backend creates anything for it:
            # ObjectStorage returns before writing a key, and fs's ``exist_ok=True``
            # mkdir of the snapshot directory itself is a no-op.
            return None
        # Idempotent -- a directory already recorded under any spelling of the path
        # is the one created -- and the parents are implied rather than stored:
        # creating ``a/b`` makes ``a`` a directory the same way seeding a file at
        # ``a/b/f`` does.
        if path not in self._dirs():
            self.dirs.add(path)
        return None

    def download_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        return self._download_dir_gen(server_id, rel_path, extra=None)

    def export_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        extra: Sequence[ExportEntry],
    ) -> AsyncIterator[bytes]:
        # A real zip of every seeded file under ``rel_path`` plus the ``extra`` entries,
        # so a round-trip test can re-open it and compare the bytes.
        return self._download_dir_gen(server_id, rel_path, extra=extra)

    async def tally_export(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        extra: Sequence[ExportEntry],
        max_members: int,
        max_bytes: int,
    ) -> ArchiveTally:
        # The adapter's walk, through this fake's own listings: a directory that
        # does not list is the miss ``list_dir`` raises, and a store whose
        # listing fails fails the tally as it would the zip. What an export
        # leaves out is not counted, and the count stops one member past either
        # bound.
        members = len(extra)
        size = sum(len(content) for _name, content in extra)
        base = _canonical(rel_path)
        stack = [base]
        while stack:
            current = stack.pop()
            for entry in await self.list_dir(
                community_id=community_id, server_id=server_id, rel_path=current
            ):
                child = entry.name if current == "." else f"{current}/{entry.name}"
                if entry.kind is FileEntryKind.DIRECTORY:
                    stack.append(child)
                    continue
                arcname = child if base == "." else child[len(base) + 1 :]
                if _left_out_of_export(rel_path, arcname, extra):
                    continue
                members += 1
                size += entry.size
                if members > max_members or size > max_bytes:
                    return ArchiveTally(members=members, size=size)
        return ArchiveTally(members=members, size=size)

    async def _download_dir_gen(
        self,
        server_id: ServerId,
        rel_path: str,
        *,
        extra: Sequence[ExportEntry] | None,
    ) -> AsyncIterator[bytes]:
        # One body for both dir-zip streams, as production has:
        # ``StorageFileStoreAdapter.download_dir`` and ``.export_dir`` both return its
        # ``_download_dir_gen``, differing only in the ``extra`` in-memory entries
        # appended after the subtree.
        #
        # Its first act is a listing of the pinned working-set view: a ``NotFoundError``
        # there becomes ``ServerFileNotFoundError`` before a byte of zip exists.
        #
        # A generator, because the adapter's body is one too: nothing is decided until
        # the caller pulls the first chunk, which is where the adapter pins its
        # snapshot.
        #
        # ``_existing_subtree`` rather than this fake's ``list_dir``: the same
        # membership, but without the ``list-dir`` event ``list_dir`` records.
        prefix, members, _ = self._existing_subtree(_canonical(rel_path), server_id)
        buf = io.BytesIO()
        # Deflated, as the adapter opens its ``ZipFile``.
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            # ``_walk_files``' walk, over this fake's membership: each level
            # name-sorted, as both backends list it (fs's ``_list_children``, the object
            # backend's ``_entries_at_level``), its files zipped as met and its
            # subdirectories pushed onto a stack, so they are descended after the files,
            # in REVERSE name order. Files only: a created directory holds none, so it
            # contributes no member. Arcnames are relative to ``rel_path``, as
            # ``_walk_files`` makes them, and ``extra`` lands after the subtree, as the
            # adapter appends it.
            stack = [prefix]
            while stack:
                current = stack.pop()
                level = {
                    path[len(current) :].split("/", 1)[0]
                    for path in members
                    if path.startswith(current)
                }
                for name in sorted(level):
                    child = current + name
                    if child in members:
                        arcname = child[len(prefix) :]
                        # An export leaves out what the adapter does.
                        if extra is None or not _left_out_of_export(
                            rel_path, arcname, extra
                        ):
                            zf.writestr(arcname, self.files[members[child]])
                    else:
                        stack.append(child + "/")
            for arcname, content in extra or ():
                if isinstance(content, StreamedContent):
                    content = b"".join([chunk async for chunk in content.open()])
                zf.writestr(arcname, content)
        yield buf.getvalue()

    async def list_versions(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileVersion]:
        _canonical(rel_path)
        return []

    async def read_version(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        max_bytes: int | None = None,
    ) -> bytes:
        _canonical(rel_path)
        raise ServerFileNotFoundError(str(server_id.value))

    async def rollback(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin | None = None,
    ) -> None:
        self.events.append((server_id, "rollback"))
        self.origins.append(origin)
        _canonical(rel_path)
        return None


class FakeClock(Clock):
    """A clock that moves only when told to.

    Its monotonic reading moves only by :meth:`advance_monotonic`, never by
    :meth:`set`, as the wall clock can step while the monotonic clock does not.
    """

    def __init__(self, now: dt.datetime) -> None:
        self._now = now
        self._monotonic = 0.0

    def set(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def advance_monotonic(self, seconds: float) -> None:
        self._monotonic += seconds

    def monotonic(self) -> float:
        return self._monotonic


def _observe(
    server: Server,
    state: ObservedState,
    at: dt.datetime,
    *,
    detail: str = "",
    reason: CrashReason | None = None,
) -> None:
    """Mirror the real adapter's one observed-state write.

    The state, its stamp and the last crash land together: the report's reason
    and bounded detail for ``crashed``, nothing for any other state.
    """

    crashed = state is ObservedState.CRASHED
    detail = bound_status_detail(detail)
    server.observed_state = state
    server.observed_at = at
    server.crash_reason = reason if crashed else None
    server.crash_detail = detail if crashed and detail else None


class FakeServerRepository(ServerRepository):
    def __init__(self) -> None:
        self.by_id: dict[ServerId, Server] = {}
        # Ordered log of the row writes a lock-gated use case makes, in the same shape
        # FakeLifecycleLock records: aliasing this onto a lock's ``events`` puts both
        # fakes on one timeline, so a test can assert the flip / update / delete
        # happened strictly between acquire and release. Appended at method entry, never
        # reassigned.
        self.events: list[tuple[ServerId, str]] = []

    @staticmethod
    def _copy(server: Server) -> Server:
        # Detach the row from the caller's entity: every whole-row writer stores this
        # and every reader returns it, so no entity crosses the fake boundary uncopied
        # in either direction. (``update`` / ``update_lifecycle`` write a narrow column
        # set rather than a row, so they copy their one mutable column themselves.)
        # Aliasing would let a use case's write-back onto its own entity rewrite what a
        # test believes was persisted, or let an edit to a loaded server land with no
        # write at all, where the adapter materializes a fresh entity per SELECT.
        #
        # ``add`` snapshots EARLIER than the adapter, which stages a ServerModel holding
        # the caller's ``config`` by reference and serializes it only at flush
        # (SqlAlchemyServerRepository.add). That is strictly MORE isolating, so it can
        # produce an extra red but not hide a bug.
        #
        # Copy depth: a new entity, plus the two jsonb column values (``config``,
        # ``backup_retention``) copied all the way down, as the adapter serializes each
        # blob whole and a nested edit (``config["properties"][k] = v``) cannot reach an
        # already-written row either.
        return replace(
            server,
            config=deepcopy(server.config),
            backup_retention=deepcopy(server.backup_retention),
        )

    def seed(self, server: Server) -> None:
        self.by_id[server.id] = self._copy(server)

    async def add(self, server: Server) -> None:
        self.events.append((server.id, "add-server"))
        self.by_id[server.id] = self._copy(server)

    async def get_by_id(self, server_id: ServerId) -> Server | None:
        # Return a detached copy so a use case that mutates the loaded entity
        # before writing does not silently mutate the "persisted" row; this lets
        # update_lifecycle compare against the actual stored desired state (the
        # compare-and-set the real adapter does in SQL).
        server = self.by_id.get(server_id)
        return None if server is None else self._copy(server)

    async def get_by_community_and_name(
        self, community_id: CommunityId, name: ServerName
    ) -> Server | None:
        for server in self.by_id.values():
            if server.community_id == community_id and server.name == name:
                return self._copy(server)
        return None

    async def list_for_community(self, community_id: CommunityId) -> list[Server]:
        return sorted(
            (
                self._copy(s)
                for s in self.by_id.values()
                if s.community_id == community_id
            ),
            key=lambda s: s.name.value,
        )

    async def list_game_ports(self) -> set[int]:
        return {s.game_port for s in self.by_id.values() if s.game_port is not None}

    async def list_bedrock_ports(self) -> set[int]:
        return {
            s.bedrock_port for s in self.by_id.values() if s.bedrock_port is not None
        }

    async def list_slugs(self) -> set[str]:
        return {s.slug for s in self.by_id.values() if s.slug}

    async def get_by_slug(self, slug: str) -> Server | None:
        for server in self.by_id.values():
            if server.slug == slug:
                return self._copy(server)
        return None

    async def list_ids_missing_game_port(self) -> list[ServerId]:
        return [s.id for s in self.by_id.values() if s.game_port is None]

    async def update(self, server: Server) -> None:
        # Mirror the real adapter's narrow column set: the UPDATE names ``name``,
        # ``config``, both ports, ``slug`` and ``updated_at``, and leaves every other
        # column as the row holds it. Storing the entity wholesale would let a caller's
        # STALE ``observed_state`` / ``observed_at`` clobber a fresher row. Inside
        # ``config``, the system JAR keys are likewise left as the row holds them. A
        # missing id matches no row: a no-op, not an insert.
        self.events.append((server.id, "update-row"))
        current = self.by_id.get(server.id)
        if current is None:
            return
        current.name = server.name
        # Copied all the way down, as in ``_copy``: the UPDATE serializes the jsonb blob
        # there and then.
        current.config = {
            **{
                key: value
                for key, value in deepcopy(server.config).items()
                if key not in SYSTEM_JAR_CONFIG_FIELDS
            },
            **{
                key: current.config[key]
                for key in SYSTEM_JAR_CONFIG_FIELDS
                if key in current.config
            },
        }
        current.game_port = server.game_port
        current.bedrock_port = server.bedrock_port
        current.slug = server.slug
        current.updated_at = server.updated_at

    async def update_backup_retention(
        self,
        server_id: ServerId,
        retention: dict[str, Any] | None,
        *,
        only_if_unset: bool = False,
    ) -> bool:
        # Mirror the real adapter's narrow single-column write: a missing id matches no
        # row, a harmless no-op. With ``only_if_unset``, neither does a row that holds a
        # policy. Copied all the way down, as in ``_copy``.
        server = self.by_id.get(server_id)
        if server is None or (only_if_unset and server.backup_retention is not None):
            return False
        server.backup_retention = deepcopy(retention)
        return True

    async def update_pinned_worker(
        self, server_id: ServerId, worker_id: WorkerId | None
    ) -> None:
        # Mirror the real adapter's narrow single-column write: a
        # missing id matches no row.
        server = self.by_id.get(server_id)
        if server is not None:
            server.pinned_worker_id = worker_id

    async def clear_creation_incomplete(self, server_id: ServerId) -> None:
        # Mirror the real adapter's narrow single-column write: a
        # missing id matches no row.
        server = self.by_id.get(server_id)
        if server is not None:
            server.creation_incomplete = False

    async def mark_deletion_incomplete(self, server_id: ServerId) -> None:
        # Mirror the real adapter's narrow single-column write: a
        # missing id matches no row.
        server = self.by_id.get(server_id)
        if server is not None:
            server.deletion_incomplete = True

    async def set_restore_incomplete(
        self, server_id: ServerId, incomplete: bool
    ) -> None:
        # Mirror the real adapter's narrow single-column write: a
        # missing id matches no row.
        server = self.by_id.get(server_id)
        if server is not None:
            server.restore_incomplete = incomplete

    async def lock(self, server_id: ServerId) -> None:
        # No concurrency in memory: the row lock is the real adapter's concern.
        return None

    async def announce_backup_schedule(
        self, server_id: ServerId, enabled: bool
    ) -> None:
        # Writes nothing, and this fake stages no status events.
        return None

    def lifecycle_matches(
        self,
        server_id: ServerId,
        *,
        expected_from: DesiredState,
        expected_assigned_worker_id: WorkerId | None,
    ) -> bool:
        """Whether the stored row passes the lifecycle compare-and-set.

        Mirrors the real adapter's predicate: the desired state and
        the assignment the caller read, an expected ``None`` matching an unassigned
        row only. One copy, for this fake and the doubles built on it.
        """

        current = self.by_id.get(server_id)
        return (
            current is not None
            and current.desired_state is expected_from
            and current.assigned_worker_id == expected_assigned_worker_id
        )

    async def update_lifecycle(
        self,
        server: Server,
        *,
        expected_from: DesiredState,
        expected_assigned_worker_id: WorkerId | None,
        write_config: bool = False,
    ) -> bool:
        self.events.append((server.id, "flip"))
        current = self.by_id.get(server.id)
        if current is None or not self.lifecycle_matches(
            server.id,
            expected_from=expected_from,
            expected_assigned_worker_id=expected_assigned_worker_id,
        ):
            return False
        # Mirror the real adapter's narrow column set: the UPDATE names
        # ``desired_state``, ``assigned_worker_id`` and ``updated_at``, and ``config``
        # only with ``write_config``.
        current.desired_state = server.desired_state
        if server.assigned_worker_id != expected_assigned_worker_id:
            # Mirror the real adapter: only a write that changes the
            # assignment sets the mark, for a placement, or clears it.
            current.awaiting_hydrate = server.assigned_worker_id is not None
            # Mirror the real adapter: it clears the refusal too.
            current.final_snapshot_refusal = None
        current.assigned_worker_id = server.assigned_worker_id
        if write_config:
            current.config = deepcopy(server.config)
        current.updated_at = server.updated_at
        return True

    async def record_observed_state(
        self,
        server_id: ServerId,
        observed_state: ObservedState,
        observed_at: dt.datetime,
        *,
        unassign: bool = False,
        expected_worker: WorkerId | None = None,
        detail: str = "",
        reason: CrashReason | None = None,
    ) -> bool:
        server = self.by_id.get(server_id)
        if server is None:
            return False
        # Mirror the real adapter's ownership condition: an asserted
        # worker must still be the assigned one, and never matches an unassigned
        # row.
        if expected_worker is not None and server.assigned_worker_id != expected_worker:
            return False
        # Mirror the real adapter's release condition: an unassign
        # needs a stopped intent.
        if unassign and server.desired_state is not DesiredState.STOPPED:
            return False
        # Mirror the real adapter's monotonic guard: drop a write
        # stamped no later than the row's current observed_at; a never-observed row
        # (observed_at is None) still accepts its first write.
        if server.observed_at is not None and observed_at <= server.observed_at:
            # Mirror the real adapter's applied flag: a dropped write reports False.
            return False
        _observe(server, observed_state, observed_at, detail=detail, reason=reason)
        if unassign:
            server.assigned_worker_id = None
            server.final_snapshot_refusal = None
        # Mirror the real adapter: a release, or a running instance,
        # owes no hydrate.
        if unassign or observed_state is ObservedState.RUNNING:
            server.awaiting_hydrate = False
        # Mirror the real adapter: the server has started since.
        if observed_state is ObservedState.RUNNING:
            server.final_snapshot_failure = None
        return True

    async def clear_assignment_after_final_snapshot(
        self, server_id: ServerId, worker_id: WorkerId, *, retry: bool = False
    ) -> bool:
        # Mirror the real adapter's guard: clear only a still desired=stopped row still
        # assigned to worker_id, or, on a retry, one already unassigned.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.desired_state is not DesiredState.STOPPED
            or (
                server.assigned_worker_id != worker_id
                and not (retry and server.assigned_worker_id is None)
            )
        ):
            return False
        server.assigned_worker_id = None
        server.awaiting_hydrate = False
        server.final_snapshot_refusal = None
        return True

    async def clear_stale_assignment(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        *,
        observed_at: dt.datetime | None,
        observe_unknown_at: dt.datetime | None = None,
    ) -> bool:
        # Mirror the real adapter's guard: the final-snapshot clear's,
        # plus the observed_at the caller read, None matching None only.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.desired_state is not DesiredState.STOPPED
            or server.assigned_worker_id != worker_id
            or server.observed_at != observed_at
        ):
            return False
        # Mirror the real adapter: unknown in the same write.
        if observe_unknown_at is not None:
            _observe(server, ObservedState.UNKNOWN, observe_unknown_at)
        server.assigned_worker_id = None
        server.awaiting_hydrate = False
        server.final_snapshot_refusal = None
        return True

    async def clear_awaiting_hydrate(
        self, server_id: ServerId, worker_id: WorkerId, *, updated_at: dt.datetime
    ) -> bool:
        # Mirror the real adapter's guard: only while worker_id holds
        # the row as the caller read it, and only a change counts.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.assigned_worker_id != worker_id
            or server.updated_at != updated_at
            or not server.awaiting_hydrate
        ):
            return False
        server.awaiting_hydrate = False
        return True

    async def record_delivered_jar(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        key: str,
        *,
        updated_at: dt.datetime,
    ) -> None:
        # Mirror the real adapter: guarded as clear_awaiting_hydrate
        # is, and only the one config key changes.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.assigned_worker_id != worker_id
            or server.updated_at != updated_at
        ):
            return
        server.config = {**server.config, JAR_DELIVERED_CONFIG_FIELD: key}

    async def mark_awaiting_hydrate(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> bool:
        # Mirror the real adapter's guard: only while worker_id holds
        # the row, and only a change counts.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.assigned_worker_id != worker_id
            or server.awaiting_hydrate
        ):
            return False
        server.awaiting_hydrate = True
        return True

    async def lock_awaiting_hydrate(self, server_id: ServerId) -> bool:
        # Nothing interleaves inside one fake unit of work, so the read alone is
        # what the real adapter's locked read returns.
        server = self.by_id.get(server_id)
        return server is not None and server.awaiting_hydrate

    async def set_final_snapshot_refusal(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        refusal: FinalSnapshotRefusal,
        *,
        retry: bool = False,
    ) -> bool:
        # Mirror the real adapter's guard: only a stop still holding worker_id, and only
        # a change counts, unless a retry.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.desired_state is not DesiredState.STOPPED
            or server.assigned_worker_id != worker_id
            or (server.final_snapshot_refusal is refusal and not retry)
        ):
            return False
        server.final_snapshot_refusal = refusal
        return True

    async def record_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        # Mirror the real adapter's guard: the row as a stop's
        # release left it.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.desired_state is not DesiredState.STOPPED
            or server.assigned_worker_id is not None
        ):
            return False
        server.final_snapshot_failure = failure
        return True

    async def record_held_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        # Mirror the real adapter's guard: the stop still held by
        # the Worker the failure names.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.desired_state is not DesiredState.STOPPED
            or server.assigned_worker_id != failure.worker_id
        ):
            return False
        server.final_snapshot_failure = failure
        return True

    async def clear_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        # Mirror the real adapter's guard: only the record read.
        server = self.by_id.get(server_id)
        if server is None or server.final_snapshot_failure != failure:
            return False
        server.final_snapshot_failure = None
        return True

    async def announce_final_snapshot_failure(self, server_id: ServerId) -> None:
        # Writes nothing, and this fake stages no status events.
        return None

    async def set_working_set_condition(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        condition: WorkingSetCondition | None,
    ) -> bool:
        # Mirror the real adapter's guard: the community's server,
        # holding something else.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.community_id != community_id
            or server.working_set_condition == condition
        ):
            return False
        server.working_set_condition = condition
        return True

    async def mark_working_set_torn(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> bool:
        # Mirror the real adapter's guard: no mark yet, and a row
        # unassigned or assigned to the Worker that holds the torn set.
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.working_set_torn_worker_id is not None
            or server.assigned_worker_id not in (None, worker_id)
        ):
            return False
        server.working_set_torn_worker_id = worker_id
        return True

    async def lock_working_set_torn(self, server_id: ServerId) -> WorkerId | None:
        # Nothing interleaves inside one fake unit of work, so the read alone is
        # what the real adapter's locked read returns.
        server = self.by_id.get(server_id)
        return None if server is None else server.working_set_torn_worker_id

    async def clear_working_set_torn(
        self, community_id: CommunityId, server_id: ServerId
    ) -> bool:
        server = self.by_id.get(server_id)
        if (
            server is None
            or server.community_id != community_id
            or server.working_set_torn_worker_id is None
        ):
            return False
        server.working_set_torn_worker_id = None
        return True

    async def mark_worker_servers_unknown(
        self, worker_id: WorkerId, observed_at: dt.datetime
    ) -> int:
        marked = 0
        for server in self.by_id.values():
            if server.assigned_worker_id != worker_id:
                continue
            # A report stamped after this write is newer and kept.
            if server.observed_at is not None and server.observed_at > observed_at:
                continue
            if server.observed_state is not ObservedState.CRASHED:
                # Only a changed state counts.
                if server.observed_state is not ObservedState.UNKNOWN:
                    marked += 1
                _observe(server, ObservedState.UNKNOWN, observed_at)
            elif server.desired_state is DesiredState.STOPPED:
                # A crash under a stopped intent keeps its crash, stamped anew.
                server.observed_at = observed_at
        return marked

    async def workers_with_trusted_observed_state(self) -> set[WorkerId]:
        return {
            server.assigned_worker_id
            for server in self.by_id.values()
            if server.assigned_worker_id is not None
            and server.observed_state
            not in (ObservedState.UNKNOWN, ObservedState.CRASHED)
        }

    async def reset_unverifiable_observed_states(self, observed_at: dt.datetime) -> int:
        non_terminal = (
            ObservedState.STARTING,
            ObservedState.RUNNING,
            ObservedState.STOPPING,
            ObservedState.RESTARTING,
        )
        count = 0
        for server in self.by_id.values():
            if (
                server.assigned_worker_id is not None
                and server.observed_state in non_terminal
            ):
                _observe(server, ObservedState.UNKNOWN, observed_at)
                count += 1
        return count

    async def running_assignment_ids_for_worker(
        self, worker_id: WorkerId, *, max_memory_limit_mb: int | None
    ) -> dict[str, int]:
        return {
            str(server.id.value): effective_memory_limit_mb(
                server.config, max_memory_limit_mb
            )
            or 0
            for server in self.by_id.values()
            if server.assigned_worker_id == worker_id
            and server.desired_state is DesiredState.RUNNING
        }

    async def list_desired_running_assigned(self) -> list[Server]:
        return [
            self._copy(server)
            for server in self.by_id.values()
            if server.desired_state is DesiredState.RUNNING
            and server.assigned_worker_id is not None
        ]

    async def list_observed_running_bedrock(self) -> list[Server]:
        return [
            self._copy(server)
            for server in self.by_id.values()
            if server.observed_state is ObservedState.RUNNING
            and server.bedrock_port is not None
            and server.assigned_worker_id is not None
        ]

    async def list_all(self) -> list[Server]:
        return [self._copy(server) for server in self.by_id.values()]

    async def list_reconcilable(self) -> list[Server]:
        out: list[Server] = []
        for server in self.by_id.values():
            running = server.desired_state is DesiredState.RUNNING
            stopped = server.desired_state is DesiredState.STOPPED
            stale_running = running and server.observed_state not in (
                ObservedState.STARTING,
                ObservedState.RUNNING,
            )
            orphan = running and server.assigned_worker_id is None
            stop_undelivered = (
                stopped and server.observed_state is ObservedState.RUNNING
            )
            # A stop wedged at (stopped, stopped, assigned): its deferred unassign never
            # ran (crash/cancel mid final-snapshot).
            stop_wedged = (
                stopped
                and server.observed_state is ObservedState.STOPPED
                and server.assigned_worker_id is not None
            )
            # A stop interrupted mid-flight, by an API restart or a worker disconnect,
            # leaves (stopped, unknown, assigned).
            stop_unknown_wedged = (
                stopped
                and server.observed_state is ObservedState.UNKNOWN
                and server.assigned_worker_id is not None
            )
            # The process died on its own under a stop intent: (stopped, crashed,
            # assigned).
            stop_crashed_wedged = (
                stopped
                and server.observed_state is ObservedState.CRASHED
                and server.assigned_worker_id is not None
            )
            # A stop whose dispatch failed after the worker emitted stopping leaves
            # (stopped, stopping, assigned), and a terminal report may never follow.
            stop_stopping_wedged = (
                stopped
                and server.observed_state is ObservedState.STOPPING
                and server.assigned_worker_id is not None
            )
            if (
                stale_running
                or orphan
                or stop_undelivered
                or stop_wedged
                or stop_unknown_wedged
                or stop_crashed_wedged
                or stop_stopping_wedged
            ):
                out.append(self._copy(server))
        return out

    async def existing_ids(self, server_ids: list[ServerId]) -> set[ServerId]:
        return {sid for sid in server_ids if sid in self.by_id}

    async def delete(self, server_id: ServerId) -> None:
        self.events.append((server_id, "delete-server"))
        self.by_id.pop(server_id, None)


class ClearCreationFailsRepository(FakeServerRepository):
    """Fails the write that ends a creation with each of ``errors`` in turn,
    then makes it, counting every attempt."""

    def __init__(self, *errors: Exception) -> None:
        super().__init__()
        self._errors = list(errors)
        self.clear_attempts = 0

    async def clear_creation_incomplete(self, server_id: ServerId) -> None:
        self.clear_attempts += 1
        if self._errors:
            raise self._errors.pop(0)
        await super().clear_creation_incomplete(server_id)


class RefusalWriteFailsRepository(FakeServerRepository):
    """Fails the write that records a final-snapshot refusal with each of
    ``errors`` in turn, then makes it, counting every attempt.
    ``refusal_retries`` is each attempt's ``retry``."""

    def __init__(self, *errors: Exception) -> None:
        super().__init__()
        self._errors = list(errors)
        self.refusal_writes = 0
        self.refusal_retries: list[bool] = []

    async def set_final_snapshot_refusal(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        refusal: FinalSnapshotRefusal,
        *,
        retry: bool = False,
    ) -> bool:
        self.refusal_writes += 1
        self.refusal_retries.append(retry)
        if self._errors:
            raise self._errors.pop(0)
        return await super().set_final_snapshot_refusal(
            server_id, worker_id, refusal, retry=retry
        )


class FakeBackupRepository(BackupRepository):
    def __init__(self) -> None:
        self.by_id: dict[BackupId, Backup] = {}
        # Ordered log of the metadata-row adds and deletions, in the same shape
        # FakeLifecycleLock records; see FakeBackupArchiveStore.events.
        self.events: list[tuple[ServerId, str]] = []
        # Ordered log of the ids ``get_by_id`` was called for, so a test can pin that
        # the backup download resolves the row a single time.
        self.get_by_id_calls: list[BackupId] = []

    @staticmethod
    def _copy(backup: Backup) -> Backup:
        # Detach the row from the caller's entity in both directions.
        # A ``Backup`` carries no mutable field -- every one is
        # a scalar, an enum, or a frozen id -- so a new entity is the full depth.
        return replace(backup)

    def seed(self, backup: Backup) -> None:
        self.by_id[backup.id] = self._copy(backup)

    async def add(self, backup: Backup) -> None:
        self.events.append((backup.server_id, "add-row"))
        self.by_id[backup.id] = self._copy(backup)

    async def get_by_id(self, backup_id: BackupId) -> Backup | None:
        self.get_by_id_calls.append(backup_id)
        backup = self.by_id.get(backup_id)
        return None if backup is None else self._copy(backup)

    async def list_for_server(self, server_id: ServerId) -> list[Backup]:
        rows = [self._copy(b) for b in self.by_id.values() if b.server_id == server_id]
        return sorted(rows, key=lambda b: b.created_at, reverse=True)

    async def delete(self, backup_id: BackupId) -> None:
        row = self.by_id.pop(backup_id, None)
        if row is not None:
            self.events.append((row.server_id, "delete-row"))

    async def update_health(self, backup_id: BackupId, health: BackupHealth) -> None:
        backup = self.by_id.get(backup_id)
        if backup is not None:
            self.by_id[backup_id] = replace(backup, health=health)

    async def update_size(self, backup_id: BackupId, size_bytes: int) -> None:
        backup = self.by_id.get(backup_id)
        if backup is not None:
            self.by_id[backup_id] = replace(backup, size_bytes=size_bytes)

    async def global_statistics(self) -> BackupStatistics:
        rows = list(self.by_id.values())
        known = [b.size_bytes for b in rows if b.size_bytes is not None]
        times = [b.created_at for b in rows]
        return BackupStatistics(
            count=len(rows),
            total_bytes=sum(known),
            unknown_size_count=len(rows) - len(known),
            newest=max(times) if times else None,
            oldest=min(times) if times else None,
        )


class FakeRowlessArchiveRepository(RowlessArchiveRepository):
    def __init__(self) -> None:
        # Each recorded archive's server and the time it was first seen with no row.
        self.first_seen: dict[str, tuple[ServerId, dt.datetime]] = {}

    async def record(
        self, server_id: ServerId, storage_refs: Iterable[str], now: dt.datetime
    ) -> dict[str, dt.datetime]:
        refs = set(storage_refs)
        for ref, (owner, _at) in list(self.first_seen.items()):
            if owner == server_id and ref not in refs:
                del self.first_seen[ref]
        for ref in refs:
            self.first_seen.setdefault(ref, (server_id, now))
        return {ref: self.first_seen[ref][1] for ref in refs}


class FakeGameSessionRepository(GameSessionRepository):
    def __init__(self) -> None:
        self.rows: list[GameSession] = []
        self.deleted_before: list[dt.datetime] = []

    def seed(self, session: GameSession) -> None:
        self.rows.append(session)

    async def list_for_server(
        self, server_id: ServerId, *, limit: int, offset: int
    ) -> list[GameSession]:
        matching = [r for r in self.rows if r.server_id == server_id]
        ordered = sorted(
            matching,
            key=lambda r: (r.started_at or dt.datetime.min, str(r.id)),
            reverse=True,
        )
        return ordered[offset : offset + limit]

    async def delete_started_before(self, cutoff: dt.datetime) -> int:
        self.deleted_before.append(cutoff)
        stale = [
            r
            for r in self.rows
            if (r.started_at is not None and r.started_at < cutoff)
            or (r.started_at is None and r.ended_at is not None and r.ended_at < cutoff)
        ]
        self.rows = [r for r in self.rows if r not in stale]
        return len(stale)


class _DuplicateGroup(Exception):
    """Driver error for a duplicate ``player_group`` INSERT.

    The same shim shape as :class:`_DuplicateAssignment` below, which carries the
    reasoning: the constraint name sits directly on the wrapped error, which
    ``integrity._constraint_name`` reaches as the driver's error.
    """

    def __init__(self) -> None:
        super().__init__("duplicate key value violates unique constraint")
        self.constraint_name = "pk_player_group"


class FakeGroupRepository(GroupRepository):
    """In-memory player-group store + attachment join.

    Groups are stored by id (returning detached copies so a use case mutating the
    loaded aggregate does not silently mutate the "persisted" one until ``save``);
    attachments are a set of ``(group_id, server_id)`` pairs.
    """

    def __init__(self) -> None:
        self.by_id: dict[GroupId, PlayerGroup] = {}
        self.attachments: set[tuple[GroupId, ServerId]] = set()
        self.sync_pending: dict[tuple[ServerId, GroupKind], uuid.UUID] = {}
        # (token, the Worker named as the holder, the store generation it was named
        # at) per (server, kind).
        self.unpublished: dict[
            tuple[ServerId, GroupKind], tuple[uuid.UUID, WorkerId | None, int | None]
        ] = {}
        # The Worker an unanswered launch carried a mark or a record to, per
        # (server, kind).
        self.pending_sent_to: dict[tuple[ServerId, GroupKind], WorkerId] = {}
        self.unpublished_sent_to: dict[tuple[ServerId, GroupKind], WorkerId] = {}

    def seed(self, group: PlayerGroup) -> None:
        self.by_id[group.id] = self._copy(group)

    @staticmethod
    def _copy(group: PlayerGroup) -> PlayerGroup:
        # ``players`` is the entity's only mutable field and holds frozen
        # ``Player`` values, so a new list is the full depth.
        return replace(group, players=list(group.players))

    def _other_holder_of_name(self, group: PlayerGroup) -> PlayerGroup | None:
        """Return the *other* group holding ``group``'s (community, kind, name)."""

        for other in self.by_id.values():
            if (
                other.id != group.id
                and other.community_id == group.community_id
                and other.kind is group.kind
                and other.name == group.name
            ):
                return other
        return None

    async def add(self, group: PlayerGroup) -> None:
        # ``id`` alone is pk_player_group, so this is an INSERT and never an upsert:
        # re-adding a stored id duplicates the key and PostgreSQL refuses the row.
        # Nothing in the integrity map names the PK, so the adapter's flush re-raises
        # the IntegrityError untranslated -- a 500. Both constraints sit on the one
        # INSERT, and which of them PostgreSQL reports when a caller violates both is
        # not modelled.
        if group.id in self.by_id:
            raise IntegrityError("INSERT INTO player_group", {}, _DuplicateGroup())
        # uq_player_group_community_kind_name refuses a second group holding one
        # community's (kind, name), and the adapter's ``add`` flushes the player_group
        # row itself, so the refusal lands inside this call as
        # GroupNameAlreadyExistsError.
        if self._other_holder_of_name(group) is not None:
            raise GroupNameAlreadyExistsError(group.name.value)
        # That same flush carries fk_player_group_community_id_community
        # (CommunityNotFoundError), which is NOT modelled: the parent row lives in the
        # community context, not in this fake.
        self.by_id[group.id] = self._copy(group)

    async def get_by_id(self, group_id: GroupId) -> PlayerGroup | None:
        group = self.by_id.get(group_id)
        return None if group is None else self._copy(group)

    async def get_by_community_kind_name(
        self, community_id: CommunityId, kind: GroupKind, name: GroupName
    ) -> PlayerGroup | None:
        for group in self.by_id.values():
            if (
                group.community_id == community_id
                and group.kind is kind
                and group.name == name
            ):
                return self._copy(group)
        return None

    async def list_for_community(self, community_id: CommunityId) -> list[PlayerGroup]:
        return [
            self._copy(g) for g in self.by_id.values() if g.community_id == community_id
        ]

    async def save(self, group: PlayerGroup) -> None:
        # Not an upsert despite the name: the adapter re-reads the row and never
        # constructs a ``PlayerGroupModel``, so ``add`` is the only insert path. A
        # concurrent delete took the row, so it raises the not-found its re-read
        # asserts, whether or not there are players left to write. The adapter's other
        # route to that not-found, fk_group_player_group_id_player_group at the
        # replacement rows' flush, also means the group is gone.
        if group.id not in self.by_id:
            raise GroupNotFoundError(str(group.id.value))
        # A rename has the same UNIQUE as ``add``: the player-row DELETE autoflushes the
        # pending name UPDATE, so a racer that took the target (community_id, kind,
        # name) since the caller's pre-check raises GroupNameAlreadyExistsError inside
        # ``save`` too.
        if self._other_holder_of_name(group) is not None:
            raise GroupNameAlreadyExistsError(group.name.value)
        self.by_id[group.id] = self._copy(group)

    async def delete(self, group_id: GroupId) -> None:
        self.by_id.pop(group_id, None)
        self.attachments = {pair for pair in self.attachments if pair[0] != group_id}

    async def attach(self, group_id: GroupId, server_id: ServerId) -> None:
        # The adapter executes the INSERT here rather than staging it, so the
        # row's two foreign keys are refusals of this call. The group side is
        # checkable locally: no row in ``by_id`` means no parent for
        # fk_server_group_group_id_player_group, which the adapter reports as
        # GroupNotFoundError.
        if group_id not in self.by_id:
            raise GroupNotFoundError(str(group_id.value))
        # fk_server_group_server_id_server (ServerNotFoundError) is NOT modelled,
        # for the same reason and with the same answer as ``add``'s community FK:
        # the server row lives in FakeServerRepository, so this fake cannot see
        # whether it exists. In fake-driven tests the server side is asserted one
        # layer up, by AttachGroup's own ``load_server`` pre-read.
        self.attachments.add((group_id, server_id))

    async def detach(self, group_id: GroupId, server_id: ServerId) -> bool:
        if (group_id, server_id) not in self.attachments:
            return False
        self.attachments.discard((group_id, server_id))
        return True

    async def is_attached(self, group_id: GroupId, server_id: ServerId) -> bool:
        return (group_id, server_id) in self.attachments

    async def lock_against_attach(
        self, community_id: CommunityId, group_id: GroupId
    ) -> None:
        # Nothing to hold: this fake has no second transaction to hold off. The
        # interleaving is pinned in tests/integration/test_group_attach_races.py.
        return None

    async def list_server_ids_for_group(self, group_id: GroupId) -> list[ServerId]:
        return sorted(
            (s for g, s in self.attachments if g == group_id),
            key=lambda s: str(s.value),
        )

    async def list_groups_for_server(self, server_id: ServerId) -> list[PlayerGroup]:
        return [
            self._copy(self.by_id[g])
            for g, s in sorted(self.attachments, key=lambda p: str(p[0].value))
            if s == server_id and g in self.by_id
        ]

    async def list_groups_for_server_kind(
        self, server_id: ServerId, kind: GroupKind
    ) -> list[PlayerGroup]:
        return [
            g for g in await self.list_groups_for_server(server_id) if g.kind is kind
        ]

    async def mark_sync_pending(
        self, server_ids: list[ServerId], kind: GroupKind
    ) -> None:
        # The adapter skips a server whose row is gone; that is NOT modelled, for
        # the reason ``attach`` gives: the server rows live in
        # FakeServerRepository, which this fake cannot see.
        for server_id in server_ids:
            self.sync_pending[(server_id, kind)] = uuid.uuid4()
            self.pending_sent_to.pop((server_id, kind), None)

    async def list_sync_pending(self, server_id: ServerId) -> list[PendingGroupSync]:
        return sorted(
            (
                PendingGroupSync(kind=kind, token=token)
                for (marked, kind), token in self.sync_pending.items()
                if marked == server_id
            ),
            key=lambda pending: pending.kind.value,
        )

    async def clear_sync_pending(
        self, server_id: ServerId, applied: list[PendingGroupSync]
    ) -> None:
        for pending in applied:
            if self.sync_pending.get((server_id, pending.kind)) == pending.token:
                del self.sync_pending[(server_id, pending.kind)]
                self.pending_sent_to.pop((server_id, pending.kind), None)

    async def mark_unpublished(
        self,
        server_id: ServerId,
        kinds: Iterable[GroupKind],
        worker_id: WorkerId,
        generation: int | None,
    ) -> None:
        # A server whose row is gone is not skipped, as in ``mark_sync_pending``.
        for kind in kinds:
            self.unpublished[(server_id, kind)] = (uuid.uuid4(), worker_id, generation)
            self.unpublished_sent_to.pop((server_id, kind), None)

    async def list_unpublished(self, server_id: ServerId) -> list[UnpublishedGroupFile]:
        return sorted(
            (
                UnpublishedGroupFile(
                    kind=kind, token=token, worker_id=holder, generation=generation
                )
                for (marked, kind), (
                    token,
                    holder,
                    generation,
                ) in self.unpublished.items()
                if marked == server_id
            ),
            key=lambda record: record.kind.value,
        )

    async def hold_unpublished(
        self,
        server_id: ServerId,
        held: list[UnpublishedGroupFile],
        worker_id: WorkerId,
        generation: int | None,
    ) -> None:
        for record in held:
            current = self.unpublished.get((server_id, record.kind))
            if current is not None and current[0] == record.token:
                self.unpublished[(server_id, record.kind)] = (
                    record.token,
                    worker_id,
                    generation,
                )
                self.unpublished_sent_to.pop((server_id, record.kind), None)

    async def release_unpublished(self, server_id: ServerId) -> None:
        for (marked, kind), (token, _, _) in list(self.unpublished.items()):
            if marked == server_id:
                self.unpublished[(marked, kind)] = (token, None, None)

    async def clear_unpublished(
        self, server_id: ServerId, published: list[UnpublishedGroupFile]
    ) -> None:
        for record in published:
            current = self.unpublished.get((server_id, record.kind))
            if current is not None and current[0] == record.token:
                del self.unpublished[(server_id, record.kind)]
                self.unpublished_sent_to.pop((server_id, record.kind), None)

    async def record_unanswered_launch(
        self,
        server_id: ServerId,
        marks: list[PendingGroupSync],
        unpublished: list[UnpublishedGroupFile],
        worker_id: WorkerId,
    ) -> None:
        for pending in marks:
            if self.sync_pending.get((server_id, pending.kind)) == pending.token:
                self.pending_sent_to[(server_id, pending.kind)] = worker_id
        for record in unpublished:
            current = self.unpublished.get((server_id, record.kind))
            if current is not None and current[0] == record.token:
                self.unpublished_sent_to[(server_id, record.kind)] = worker_id

    async def resolve_unanswered_launch(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> None:
        kinds = [
            kind
            for (marked, kind), sent_to in list(self.pending_sent_to.items())
            if marked == server_id and sent_to == worker_id
        ]
        for kind in kinds:
            del self.sync_pending[(server_id, kind)]
            del self.pending_sent_to[(server_id, kind)]
        for (marked, kind), sent_to in list(self.unpublished_sent_to.items()):
            if marked == server_id and sent_to == worker_id:
                token = self.unpublished[(marked, kind)][0]
                self.unpublished[(marked, kind)] = (token, worker_id, None)
                del self.unpublished_sent_to[(marked, kind)]
        await self.mark_unpublished(server_id, kinds, worker_id, None)


class FakePluginRepository(PluginRepository):
    def __init__(self) -> None:
        self.by_id: dict[PluginId, ServerPlugin] = {}
        # The servers the rows belong to, for the lookups scoped to a community: the
        # unit of work that holds this repository sets it. A row whose server it does
        # not hold is in no community, as the adapter's join with ``server`` has it.
        self.servers: FakeServerRepository | None = None
        # Ordered log of the plugin-row inserts, in the same shape FakeLifecycleLock
        # records: aliasing this onto a lock's ``events`` puts both fakes on one
        # timeline, so the import-plugins test can assert the row insert happened
        # strictly between acquire and release. Appended at method entry, never
        # reassigned.
        self.events: list[tuple[ServerId, str]] = []

    @staticmethod
    def _copy(plugin: ServerPlugin) -> ServerPlugin:
        # Detach the row from the caller's entity in both directions, as
        # ``FakeServerRepository._copy`` does.
        #
        # Copy depth: a new entity plus the five jsonb columns copied all the way down.
        # ``dependencies`` and ``catalog_dependencies`` hold dicts, so a one-level copy
        # would still let an in-place edit of an element reach an already-written row;
        # the adapter serializes each column whole, so it cannot.
        return replace(
            plugin,
            provides=deepcopy(plugin.provides),
            aliases=deepcopy(plugin.aliases),
            provided_versions=deepcopy(plugin.provided_versions),
            dependencies=deepcopy(plugin.dependencies),
            mc_versions=deepcopy(plugin.mc_versions),
            catalog_dependencies=deepcopy(plugin.catalog_dependencies),
            previous=deepcopy(plugin.previous),
        )

    def seed(self, plugin: ServerPlugin) -> None:
        self.by_id[plugin.id] = self._copy(plugin)

    async def add(self, plugin: ServerPlugin) -> None:
        self.events.append((plugin.server_id, "add-plugin"))
        self.by_id[plugin.id] = self._copy(plugin)

    async def get_by_id(
        self, server_id: ServerId, plugin_id: PluginId
    ) -> ServerPlugin | None:
        plugin = self.by_id.get(plugin_id)
        if plugin is not None and plugin.server_id != server_id:
            return None
        return None if plugin is None else self._copy(plugin)

    async def list_for_server(self, server_id: ServerId) -> list[ServerPlugin]:
        return sorted(
            (self._copy(p) for p in self.by_id.values() if p.server_id == server_id),
            key=lambda p: (p.display_name, str(p.id.value)),
        )

    async def enabled_geyser_server_ids(
        self, server_ids: Iterable[ServerId]
    ) -> set[ServerId]:
        return {
            server_id
            for server_id in server_ids
            if has_enabled_geyser(await self.list_for_server(server_id))
        }

    async def delete(self, plugin_id: PluginId) -> None:
        self.by_id.pop(plugin_id, None)

    async def get_by_rel_path(
        self, server_id: ServerId, rel_path: str
    ) -> ServerPlugin | None:
        # Normalize the .disabled suffix so a clean path and its disabled variant
        # share the same per-server slot, mirroring the adapter:
        # prefer an exact-path match, else fall back to the suffix sibling.
        clean = strip_disabled_suffix(rel_path)
        candidates = [
            plugin
            for plugin in self.by_id.values()
            if plugin.server_id == server_id
            and strip_disabled_suffix(plugin.rel_path) == clean
        ]
        exact = next((p for p in candidates if p.rel_path == rel_path), None)
        if exact is not None:
            return self._copy(exact)
        return self._copy(candidates[0]) if candidates else None

    async def update(self, plugin: ServerPlugin) -> None:
        # Mirror the adapter's ``UPDATE server_plugin ... WHERE id = :id``: a missing id
        # matches no row, so nothing is written and no row appears.
        if plugin.id not in self.by_id:
            return
        # A different row on the same server already at this rel_path violates
        # uq_server_plugin_server_rel, which the adapter translates to
        # PluginAlreadyExistsError.
        if any(
            other.id != plugin.id
            and other.server_id == plugin.server_id
            and other.rel_path == plugin.rel_path
            for other in self.by_id.values()
        ):
            raise PluginAlreadyExistsError(plugin.rel_path)
        self.by_id[plugin.id] = self._copy(plugin)

    async def list_catalog_plugins(self, server_id: ServerId) -> list[ServerPlugin]:
        return sorted(
            (
                self._copy(p)
                for p in self.by_id.values()
                if p.server_id == server_id
                and p.source in CATALOG_SOURCES
                and p.source_project_id is not None
            ),
            key=lambda p: (p.display_name, str(p.id.value)),
        )

    async def get_by_source_project_id(
        self, server_id: ServerId, source_project_id: str
    ) -> ServerPlugin | None:
        for plugin in self.by_id.values():
            if (
                plugin.server_id == server_id
                and plugin.source_project_id == source_project_id
            ):
                return self._copy(plugin)
        return None

    async def all_sha256s(self) -> set[str]:
        rows = list(self.by_id.values())
        rows += [old for p in rows if p.previous and (old := row_before_change(p))]
        return {p.sha256 for p in rows if p.sha256 is not None}

    async def servers_with_owed_changes(self) -> set[ServerId]:
        return {p.server_id for p in self.by_id.values() if p.previous is not None}

    async def servers_with_facts_not_by(self, parser: str) -> set[ServerId]:
        return {p.server_id for p in self.by_id.values() if p.manifest_parser != parser}

    async def update_manifest_facts(self, plugin: ServerPlugin) -> None:
        row = self.by_id.get(plugin.id)
        if (
            row is None
            or (row.sha256, row.checksum_sha512)
            != (plugin.sha256, plugin.checksum_sha512)
            or row.previous is not None
        ):
            return
        self.by_id[plugin.id] = self._copy(
            replace(
                row,
                mod_identifier=plugin.mod_identifier,
                provides=plugin.provides,
                aliases=plugin.aliases,
                provided_versions=plugin.provided_versions,
                dependencies=plugin.dependencies,
                mc_versions=plugin.mc_versions,
                mod_sides=plugin.mod_sides,
                manifest_parser=plugin.manifest_parser,
            )
        )

    def _in_community(self, plugin: ServerPlugin, community_id: CommunityId) -> bool:
        server = (
            None if self.servers is None else self.servers.by_id.get(plugin.server_id)
        )
        return server is not None and server.community_id == community_id

    async def find_catalog_provenance_by_sha512(
        self, checksum_sha512: str, *, community_id: CommunityId
    ) -> CatalogProvenance | None:
        for plugin in self.by_id.values():
            if (
                self._in_community(plugin, community_id)
                and plugin.checksum_sha512 == checksum_sha512
                and plugin.source in CATALOG_SOURCES
                and plugin.source_project_id is not None
            ):
                return CatalogProvenance(
                    source=plugin.source,
                    project_id=plugin.source_project_id,
                    source_version_id=plugin.source_version_id,
                    version_number=plugin.version_number,
                )
        return None

    async def find_catalog_version_by_sha512(
        self,
        checksum_sha512: str,
        *,
        community_id: CommunityId,
        source: PluginSource,
        project_id: str,
    ) -> tuple[str, str | None] | None:
        for plugin in self.by_id.values():
            if (
                self._in_community(plugin, community_id)
                and plugin.checksum_sha512 == checksum_sha512
                and plugin.source is source
                and plugin.source_project_id == project_id
                and plugin.source_version_id is not None
            ):
                return plugin.source_version_id, plugin.version_number
        return None

    async def find_sha256_by_sha512(self, checksum_sha512: str) -> str | None:
        for plugin in self.by_id.values():
            if plugin.checksum_sha512 == checksum_sha512 and plugin.sha256 is not None:
                return plugin.sha256
        return None


class _DuplicateAssignment(Exception):
    """``_FakeOrig``-shaped driver error for a duplicate assignment INSERT.

    Named for the shim in ``tests/servers/test_unit_of_work_translation.py``,
    which this matches: the constraint name sits directly on the wrapped error.
    Production's is one indirection deeper -- ``exc.orig`` is the asyncpg
    dialect's own wrapper, and the name lives on the asyncpg error behind it.
    ``integrity._constraint_name`` reads SQLAlchemy's ``driver_exception``, which
    is the wrapped error here and the asyncpg error in production, so a caller
    translating this error resolves the same name either way.
    """

    def __init__(self) -> None:
        super().__init__("duplicate key value violates unique constraint")
        self.constraint_name = "pk_server_resource_pack_assignments"


class FakeResourcePackRepository(ResourcePackRepository):
    def __init__(self) -> None:
        self.packs: dict[ResourcePackId, ResourcePack] = {}
        self.assignments: dict[ServerId, ResourcePackAssignment] = {}

    @staticmethod
    def _copy(pack: ResourcePack) -> ResourcePack:
        # Neither row type carries a mutable field, so a new entity is the full
        # depth.
        return replace(pack)

    @staticmethod
    def _copy_assignment(
        assignment: ResourcePackAssignment,
    ) -> ResourcePackAssignment:
        return replace(assignment)

    async def add(self, pack: ResourcePack) -> None:
        self.packs[pack.id] = self._copy(pack)

    async def get_by_id(self, pack_id: ResourcePackId) -> ResourcePack | None:
        pack = self.packs.get(pack_id)
        return None if pack is None else self._copy(pack)

    async def list_all(self) -> list[ResourcePack]:
        return sorted(
            (self._copy(p) for p in self.packs.values()),
            key=lambda p: (p.display_name, str(p.id.value)),
        )

    async def delete(self, pack_id: ResourcePackId) -> None:
        # fk_srv_rp_assignments_resource_pack_id_resource_packs has no ``ON DELETE
        # CASCADE`` and is not DEFERRABLE, so the adapter's DELETE is refused while an
        # assignment still references the pack, translated to ResourcePackInUseError.
        if any(a.resource_pack_id == pack_id for a in self.assignments.values()):
            raise ResourcePackInUseError(str(pack_id.value))
        self.packs.pop(pack_id, None)

    async def add_assignment(self, assignment: ResourcePackAssignment) -> None:
        # The same FK in the opposite direction: the adapter's INSERT is refused when
        # the pack the row names is gone, translated to ResourcePackNotFoundError (404,
        # not 409).
        if assignment.resource_pack_id not in self.packs:
            raise ResourcePackNotFoundError(str(assignment.resource_pack_id.value))
        # ``server_id`` alone is pk_server_resource_pack_assignments, so this is an
        # INSERT and never an upsert: a server that already has an assignment duplicates
        # the key and PostgreSQL refuses the row. Nothing in the integrity map names the
        # PK, so the adapter's own flush re-raises the IntegrityError untranslated -- a
        # 500. AssignResourcePack deletes the existing row first.
        if assignment.server_id in self.assignments:
            raise IntegrityError(
                "INSERT INTO server_resource_pack_assignments",
                {},
                _DuplicateAssignment(),
            )
        self.assignments[assignment.server_id] = self._copy_assignment(assignment)

    async def get_assignment_by_server(
        self, server_id: ServerId
    ) -> ResourcePackAssignment | None:
        assignment = self.assignments.get(server_id)
        return None if assignment is None else self._copy_assignment(assignment)

    async def delete_assignment(self, server_id: ServerId) -> None:
        self.assignments.pop(server_id, None)

    async def list_assignments_for_pack(
        self, pack_id: ResourcePackId
    ) -> list[ResourcePackAssignment]:
        return [
            self._copy_assignment(a)
            for a in self.assignments.values()
            if a.resource_pack_id == pack_id
        ]


class FakeScheduleRepository(ScheduleRepository):
    """In-memory schedule store.

    Stored by id, returning detached copies so a use case mutating the loaded
    entity does not silently mutate the "persisted" one until ``update``.
    ``list_for_server`` mirrors the adapter's name ordering.
    """

    def __init__(self) -> None:
        self.by_id: dict[ScheduleId, Schedule] = {}

    def seed(self, schedule: Schedule) -> None:
        self.by_id[schedule.id] = self._copy(schedule)

    @staticmethod
    def _copy(schedule: Schedule) -> Schedule:
        # ``cadence`` and every ``warning_steps`` element are frozen and the
        # tuple itself is immutable, so a new entity is the full depth.
        return replace(schedule)

    async def add(self, schedule: Schedule) -> None:
        self.by_id[schedule.id] = self._copy(schedule)

    async def get_by_id(self, schedule_id: ScheduleId) -> Schedule | None:
        schedule = self.by_id.get(schedule_id)
        return None if schedule is None else self._copy(schedule)

    async def lock(self, schedule_id: ScheduleId) -> Schedule | None:
        # No concurrency in memory: the row lock is the real adapter's concern.
        return await self.get_by_id(schedule_id)

    async def get_ref(self, schedule_id: ScheduleId) -> ScheduleRef | None:
        # The un-hydrated lookup. A fake holds entities, so it can never carry a
        # corrupt row; the adapter's behaviour on one is pinned against the real
        # database (tests/integration/test_schedule_repositories.py).
        schedule = self.by_id.get(schedule_id)
        if schedule is None:
            return None
        return ScheduleRef(
            id=schedule.id, server_id=schedule.server_id, action=schedule.action
        )

    async def list_due(self, now: dt.datetime) -> list[Schedule]:
        due = [
            self._copy(s)
            for s in self.by_id.values()
            if s.enabled and s.next_run_at is not None and s.next_run_at <= now
        ]
        return sorted(due, key=lambda s: (s.next_run_at or now, s.id.value))

    async def list_warning_candidates(
        self, now: dt.datetime, until: dt.datetime
    ) -> list[Schedule]:
        # Mirror the adapter's look-ahead: enabled stop/restart rows whose
        # occurrence is still ahead but within the max warning offset.
        hits = [
            self._copy(s)
            for s in self.by_id.values()
            if s.enabled
            and s.action in (ScheduleAction.STOP, ScheduleAction.RESTART)
            and s.next_run_at is not None
            and now < s.next_run_at <= until
        ]
        return sorted(hits, key=lambda s: (s.next_run_at or until, s.id.value))

    async def list_for_server(self, server_id: ServerId) -> list[Schedule]:
        return sorted(
            (self._copy(s) for s in self.by_id.values() if s.server_id == server_id),
            key=lambda s: s.name,
        )

    async def enabled_backup_server_ids(
        self, server_ids: Iterable[ServerId]
    ) -> set[ServerId]:
        wanted = set(server_ids)
        return {
            s.server_id
            for s in self.by_id.values()
            if s.server_id in wanted and s.action is ScheduleAction.BACKUP and s.enabled
        }

    async def update(self, schedule: Schedule) -> None:
        # Mirror the adapter's staged UPDATE: a missing id matches no row.
        if schedule.id in self.by_id:
            self.by_id[schedule.id] = self._copy(schedule)

    async def advance_run_state(
        self,
        schedule_id: ScheduleId,
        *,
        fired_occurrence: dt.datetime,
        next_run_at: dt.datetime,
        last_run_at: dt.datetime | None,
    ) -> None:
        # Mirror the adapter's guarded bookkeeping UPDATE: only an enabled row
        # whose next_run_at still matches the fired occurrence is advanced; a
        # disabled/deleted/concurrently-edited schedule is silently left
        # untouched.
        schedule = self.by_id.get(schedule_id)
        if schedule is None or not schedule.enabled:
            return
        if schedule.next_run_at != fired_occurrence:
            return
        self.by_id[schedule_id] = replace(
            schedule, next_run_at=next_run_at, last_run_at=last_run_at
        )

    async def delete(self, schedule_id: ScheduleId) -> None:
        self.by_id.pop(schedule_id, None)


class FakeScheduleRunRepository(ScheduleRunRepository):
    """In-memory schedule-run history store."""

    def __init__(self) -> None:
        self.rows: list[ScheduleRun] = []

    @staticmethod
    def _copy(run: ScheduleRun) -> ScheduleRun:
        # A ``ScheduleRun`` carries no mutable field, so a new entity is the full
        # depth.
        return replace(run)

    def seed(self, run: ScheduleRun) -> None:
        self.rows.append(self._copy(run))

    async def add(self, run: ScheduleRun) -> None:
        if all(r.id != run.id for r in self.rows):
            self.rows.append(self._copy(run))

    async def list_for_schedule(self, schedule_id: ScheduleId) -> list[ScheduleRun]:
        return sorted(
            (self._copy(r) for r in self.rows if r.schedule_id == schedule_id),
            key=lambda r: (r.started_at, str(r.id.value)),
            reverse=True,
        )

    async def prune_for_schedule(self, schedule_id: ScheduleId, *, keep: int) -> None:
        kept = await self.list_for_schedule(schedule_id)
        stale = {r.id for r in kept[keep:]}
        self.rows = [r for r in self.rows if r.id not in stale]


class FakeServerNotifier(ServerNotifier):
    """Records published notifications for the runner tests."""

    def __init__(self) -> None:
        self.notifications: list[
            tuple[ServerId, str, ScheduleAction, ScheduleRunOutcome | None, str]
        ] = []

    def notify(
        self,
        *,
        server_id: ServerId,
        kind: str,
        action: ScheduleAction,
        outcome: ScheduleRunOutcome | None = None,
        detail: str = "",
    ) -> None:
        self.notifications.append((server_id, kind, action, outcome, detail))


class FakeUnitOfWork(UnitOfWork):
    # Narrow the Port-declared attribute types to the concrete fakes so tests can
    # reach their inspection helpers without casts.
    servers: FakeServerRepository
    backups: FakeBackupRepository
    groups: FakeGroupRepository
    game_sessions: FakeGameSessionRepository
    plugins: FakePluginRepository
    resource_packs: FakeResourcePackRepository
    schedules: FakeScheduleRepository
    schedule_runs: FakeScheduleRunRepository
    rowless_archives: FakeRowlessArchiveRepository

    def __init__(
        self,
        servers: FakeServerRepository | None = None,
        backups: FakeBackupRepository | None = None,
        groups: FakeGroupRepository | None = None,
        game_sessions: FakeGameSessionRepository | None = None,
        plugins: FakePluginRepository | None = None,
        resource_packs: FakeResourcePackRepository | None = None,
        schedules: FakeScheduleRepository | None = None,
        schedule_runs: FakeScheduleRunRepository | None = None,
    ) -> None:
        self.servers = servers or FakeServerRepository()
        self.backups = backups or FakeBackupRepository()
        self.groups = groups or FakeGroupRepository()
        self.game_sessions = game_sessions or FakeGameSessionRepository()
        self.plugins = plugins or FakePluginRepository()
        self.plugins.servers = self.servers
        self.resource_packs = resource_packs or FakeResourcePackRepository()
        self.schedules = schedules or FakeScheduleRepository()
        self.schedule_runs = schedule_runs or FakeScheduleRunRepository()
        self.rowless_archives = FakeRowlessArchiveRepository()
        self.commits = 0

    async def __aenter__(self) -> "FakeUnitOfWork":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    @asynccontextmanager
    async def savepoint(self) -> AsyncIterator[None]:
        # Nothing to scope: this fake keys rows into dicts rather than staging them in a
        # transaction. The behaviour that needs a real savepoint is pinned in
        # tests/integration/test_backup_plugin_reconcile.py.
        yield

    def is_transient(self, exc: BaseException) -> bool:
        # The real adapter's classification, so a test fails this fake with
        # what the database would raise.
        return is_transient_database_error(exc)


class ExitHookUnitOfWork(FakeUnitOfWork):
    """A :class:`FakeUnitOfWork` that runs a hook as its next block exits.

    The exit is an await, the point where another task, such as a Worker
    session's teardown, interleaves with the use case.
    """

    def __init__(self, servers: FakeServerRepository | None = None) -> None:
        super().__init__(servers=servers)
        self._on_exit: Callable[[], None] | None = None

    def arm(self, on_exit: Callable[[], None]) -> None:
        self._on_exit = on_exit

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        on_exit, self._on_exit = self._on_exit, None
        if on_exit is not None:
            on_exit()


class SessionTrackingUnitOfWork(FakeUnitOfWork):
    """A :class:`FakeUnitOfWork` that knows whether one of its blocks is open.

    The real adapter opens a session on entry, and the session holds a pool
    connection from its first statement until the block exits, so a store call
    made inside a block keeps that connection checked out for as long as the call
    takes. ``open`` says whether a block is open now. Entering a
    block while one is open fails: the real adapter keeps a single session, which
    a nested entry would replace and leak.
    """

    open = False

    async def __aenter__(self) -> "SessionTrackingUnitOfWork":
        assert not self.open, "a unit-of-work block was entered inside another"
        self.open = True
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.open = False


class DatabaseOutageError(ConnectionError):
    """What :class:`OutageUnitOfWork` raises while its database is down."""


class OutageUnitOfWork(FakeUnitOfWork):
    """A :class:`FakeUnitOfWork` whose database can go down.

    While ``down`` is set, opening a block raises :class:`DatabaseOutageError`, so
    nothing in the block runs: a seam for a database that fails before any COMMIT
    is sent. It does not model the real adapter, which opens a block without
    touching the database; there the fault lands on the first statement, for a
    backup's row the INSERT its savepoint sends. The fault is at the entry rather
    than in ``commit``: this fake applies an add or a delete at once, so a failing
    commit would not undo it.
    """

    down = False

    async def __aenter__(self) -> "OutageUnitOfWork":
        if self.down:
            raise DatabaseOutageError("database unreachable")
        return self


class CommitAnswerLostUnitOfWork(FakeUnitOfWork):
    """A :class:`FakeUnitOfWork` whose next commit lands and then raises
    ``lost_answer``, once it is set: a COMMIT whose answer was lost with its
    connection, or a caller cancelled at its await. This
    fake applies a write at once, so the write stands."""

    lost_answer: BaseException | None = None

    async def commit(self) -> None:
        await super().commit()
        if self.lost_answer is not None:
            lost, self.lost_answer = self.lost_answer, None
            raise lost


class RefusalExitFailsUnitOfWork(FakeUnitOfWork):
    """A :class:`FakeUnitOfWork` whose first block that writes a final-snapshot
    refusal and commits raises :class:`DatabaseOutageError` as it exits: the real
    adapter's rollback or close failing after its COMMIT returned and published
    the frames. Once only."""

    servers: RefusalWriteFailsRepository

    def __init__(self, servers: RefusalWriteFailsRepository) -> None:
        super().__init__(servers=servers)
        self._spent = False
        self._writes_at_entry = 0
        self._committed = False

    async def __aenter__(self) -> "RefusalExitFailsUnitOfWork":
        self._writes_at_entry = self.servers.refusal_writes
        self._committed = False
        return self

    async def commit(self) -> None:
        await super().commit()
        self._committed = True

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if (
            not self._spent
            and exc is None
            and self._committed
            and self.servers.refusal_writes > self._writes_at_entry
        ):
            self._spent = True
            raise DatabaseOutageError("connection closed after the commit")


@dataclass
class BumpHookStopIntents(StopIntentCounter):
    """A :class:`StopIntentCounter` that runs ``on_bump`` after the next bump."""

    on_bump: Callable[[], None] | None = None

    def bump(
        self, server_id: ServerId, *, flipped_at: dt.datetime | None = None
    ) -> None:
        super().bump(server_id, flipped_at=flipped_at)
        on_bump, self.on_bump = self.on_bump, None
        if on_bump is not None:
            on_bump()


def session_ends_as_step_a_exits(
    cp: FakeControlPlane,
    worker_id: WorkerId,
    *,
    at: dt.datetime,
    servers: FakeServerRepository | None = None,
) -> tuple[ExitHookUnitOfWork, BumpHookStopIntents]:
    """A unit of work and stop intents that end a session between Steps A and B.

    A stale clear bumps the stop-intent count inside its Step A unit of work,
    so the first exit after that bump is Step A's own: ``worker_id``'s session
    ends there, at ``at``. Once only.
    """

    uow = ExitHookUnitOfWork(servers=servers)
    intents = BumpHookStopIntents(
        on_bump=lambda: uow.arm(lambda: cp.end_session(worker_id, at=at))
    )
    return uow, intents


class FakeLifecycleLock(LifecycleLock):
    """Recording :class:`LifecycleLock` double for the use-case tests.

    Records ``(server_id, "acquire"|"release")`` events in order so a test can
    assert a gated use case (and StartServer's flip) takes the lock around its
    work. On its own that only shows the lock was taken and dropped, not that
    anything happened in between; a test that needs the *around* pins its
    collaborators' ``events`` list onto this one, which puts
    every recorded call on a single timeline. The actual cross-connection
    blocking is pinned against a real PostgreSQL advisory lock in the
    integration suite.

    Each ``ensure_held`` on the held lock records ``(server_id, "check")`` on the
    same timeline. ``checks_before_loss`` loses the lock: that many
    checks pass, and every later one raises :class:`LifecycleLockLostError`, so
    ``0`` fails the first check.
    """

    def __init__(self) -> None:
        self.events: list[tuple[ServerId, str]] = []
        self.checks_before_loss: int | None = None

    @asynccontextmanager
    async def hold(self, server_id: ServerId) -> "AsyncIterator[HeldLifecycleLock]":
        self.events.append((server_id, "acquire"))
        try:
            yield _FakeHeldLifecycleLock(self, server_id)
        finally:
            self.events.append((server_id, "release"))

    async def _check(self, server_id: ServerId) -> None:
        self.events.append((server_id, "check"))
        if self.checks_before_loss is not None:
            if self.checks_before_loss == 0:
                raise LifecycleLockLostError(str(server_id.value))
            self.checks_before_loss -= 1


class _FakeHeldLifecycleLock(HeldLifecycleLock):
    def __init__(self, lock: FakeLifecycleLock, server_id: ServerId) -> None:
        self._lock = lock
        self._server_id = server_id

    async def ensure_held(self) -> None:
        await self._lock._check(self._server_id)


class FakeControlPlane(ControlPlane):
    """In-memory control-plane seam for the lifecycle use-case tests.

    Records every dispatch and assignment mutation, and returns configurable
    placement / command outcomes so a test can drive the happy path, the
    no-eligible-worker path, and the dispatch-failure compensation path.
    """

    def __init__(
        self,
        *,
        place_to: WorkerId | None = None,
        outcome: CommandOutcome | None = None,
        outcomes: dict[str, CommandOutcome] | None = None,
        raise_unavailable: bool = False,
        unavailable_kinds: set[str] | None = None,
        connected: dict[WorkerId, bool] | None = None,
        held: dict[tuple[WorkerId, ServerId], int] | None = None,
        offline_since: dict[WorkerId, dt.datetime] | None = None,
        session_ended_at: dict[WorkerId, dt.datetime] | None = None,
        hydrate_timeout_seconds: float = 600.0,
        pin_refusals: dict[WorkerId, PinnedWorkerState] | None = None,
    ) -> None:
        self._place_to = place_to
        # The pinned Workers that refuse a placement, and why: a
        # placement pinned to one of them returns its state and reserves
        # nothing, while any other placement still lands on ``place_to``.
        self._pin_refusals = pin_refusals or {}
        # The start's hydrate budget, and the timeout each hydrate was handed out
        # of it: ``None`` is the whole budget.
        self._hydrate_timeout_seconds = hydrate_timeout_seconds
        self.hydrate_timeouts: list[float | None] = []
        self._outcome = outcome or CommandOutcome(status=CommandStatus.OK)
        # Per-kind overrides let a test fail one dispatch (e.g. start) while another
        # succeeds (e.g. hydrate); kinds absent here fall back to ``outcome``.
        self._outcomes = outcomes or {}
        self._raise_unavailable = raise_unavailable
        # Per-kind WorkerUnavailableError: a test can make only ``start`` raise
        # (a timeout/lost response) while ``hydrate`` succeeds, exercising the
        # post-dispatch stickiness path.
        self._unavailable_kinds = unavailable_kinds or set()
        # Worker-connectivity map for the scheduler's skip-disconnected path; a
        # worker absent here is treated as connected.
        self._connected = connected or {}
        # The instant each Worker first read disconnected; a Worker
        # absent here reads None, as one that never registered with this process.
        self.offline_since = offline_since or {}
        # The instant each Worker's session ended; a Worker absent
        # here reads None, as one whose session is current or that never
        # registered with this process.
        self.session_ended_at = session_ended_at or {}
        # Held-working-set generation map for the skip-hydrate decision;
        # a (worker, server) pair absent here returns None (NOT held), so the default
        # is to hydrate. ``held`` is what the Workers advertised at registration.
        self._held = held or {}
        # The pairs record_held_generation wrote since.
        self._held_recorded: set[tuple[WorkerId, ServerId]] = set()
        # Every record_held_generation call — (worker, server, generation)
        # — so a test can pin the value recorded and the paths that record nothing.
        self.recorded_held: list[tuple[WorkerId, ServerId, int]] = []
        self.dispatched: list[tuple[str, WorkerId, ServerId]] = []
        # Command lines forwarded through command() — (server, line) — so a test
        # can assert the exact broadcast a scheduled warning sends.
        self.commands: list[tuple[ServerId, str]] = []
        self.incremented: list[WorkerId] = []
        self.decremented: list[WorkerId] = []
        # The (worker, server) placements reserved by place() and the reservations
        # released before commit, so a test can assert the reservation lifecycle.
        self.reserved: list[tuple[WorkerId, ServerId]] = []
        self.released: list[tuple[WorkerId, ServerId]] = []
        # The ``force`` flag of the last stop dispatch, so a test can assert the
        # use case forwarded the caller's choice.
        self.stop_force: bool | None = None
        # The edits each start and restart carried, in dispatch order.
        self.start_edits: list[tuple[FileEdit, ...]] = []
        self.restart_edits: list[tuple[FileEdit, ...]] = []
        # What an unpinned placement answers while ``place_to`` is ``None``.
        self.no_worker_state = NoWorkerState.NOT_CONNECTED

    async def place(
        self,
        *,
        server_id: ServerId,
        memory_limit_mb: int | None = None,
        committed_by_worker: dict[WorkerId, CommittedResources] | None = None,
        pinned_worker_id: WorkerId | None = None,
        preferred_worker_id: WorkerId | None = None,
    ) -> WorkerId | PinnedWorkerState | NoWorkerState:
        # Record the resource-aware placement inputs so a test can assert the use case
        # summed the committed accounting and forwarded the request's memory; the
        # placement decision itself stays the configured stub. Record the reservation so
        # a test can assert the chosen worker was reserved.
        self.place_memory_limit_mb = memory_limit_mb
        self.place_committed_by_worker = committed_by_worker or {}
        if pinned_worker_id is not None and pinned_worker_id in self._pin_refusals:
            return self._pin_refusals[pinned_worker_id]
        if self._place_to is None:
            return self.no_worker_state
        self.reserved.append((self._place_to, server_id))
        return self._place_to

    def is_worker_connected(self, *, worker_id: WorkerId) -> bool:
        return self._connected.get(worker_id, True)

    def worker_offline_since(self, *, worker_id: WorkerId) -> dt.datetime | None:
        return self.offline_since.get(worker_id)

    def worker_session_ended_at(self, *, worker_id: WorkerId) -> dt.datetime | None:
        return self.session_ended_at.get(worker_id)

    def end_session(self, worker_id: WorkerId, *, at: dt.datetime) -> None:
        """``worker_id``'s session ends at ``at``."""

        self._connected[worker_id] = False
        self.offline_since[worker_id] = at
        self.session_ended_at[worker_id] = at

    def record_held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId, generation: int
    ) -> None:
        # Mirror the real registry: refresh the held entry and record the
        # call so a test can assert WHICH generation was recorded, and when it was not.
        self._held[(worker_id, server_id)] = generation
        self._held_recorded.add((worker_id, server_id))
        self.recorded_held.append((worker_id, server_id, generation))

    def forget_held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> None:
        self._held.pop((worker_id, server_id), None)
        self._held_recorded.discard((worker_id, server_id))

    def held_generation_recorded(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> bool:
        return (worker_id, server_id) in self._held_recorded

    def held_generation(
        self, *, worker_id: WorkerId, server_id: ServerId
    ) -> int | None:
        return self._held.get((worker_id, server_id))

    def holds_fresh_working_set(
        self, *, worker_id: WorkerId, server_id: ServerId, store: StoreStamp
    ) -> bool:
        return may_skip_hydrate(
            self._held.get((worker_id, server_id)),
            store,
            worker_id,
            held_recorded=(worker_id, server_id) in self._held_recorded,
        )

    def increment_assignment(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        self.incremented.append(worker_id)

    def release_reservation(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        self.released.append((worker_id, server_id))

    def decrement_assignment(self, *, worker_id: WorkerId, server_id: ServerId) -> None:
        self.decremented.append(worker_id)

    async def _record(
        self, kind: str, worker_id: WorkerId, server_id: ServerId
    ) -> CommandOutcome:
        if self._raise_unavailable or kind in self._unavailable_kinds:
            from mc_server_dashboard_api.servers.domain.control_plane import (
                WorkerUnavailableError,
            )

            # Record the per-kind raise so a test can assert the dispatch was attempted
            # (e.g. start sent, response lost); the global flag does not record.
            if kind in self._unavailable_kinds:
                self.dispatched.append((kind, worker_id, server_id))
            raise WorkerUnavailableError(str(worker_id.value))
        self.dispatched.append((kind, worker_id, server_id))
        return self._outcomes.get(kind, self._outcome)

    async def start(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        server_type: ServerType,
        jar_relpath: str,
        minecraft_version: str,
        memory_limit_bytes: int,
        cpu_millis: int,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        self.start_edits.append(tuple(edits))
        self.start_launch_server_type = server_type
        self.start_jar_relpath = jar_relpath
        self.start_memory_limit_bytes = memory_limit_bytes
        self.start_cpu_millis = cpu_millis
        self.start_server_properties_seed = server_properties_seed
        return await self._record("start", worker_id, server_id)

    async def stop(
        self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
    ) -> CommandOutcome:
        self.stop_force = force
        return await self._record("stop", worker_id, server_id)

    async def restart(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        self.restart_edits.append(tuple(edits))
        self.restart_server_properties_seed = server_properties_seed
        return await self._record("restart", worker_id, server_id)

    async def command(
        self, *, worker_id: WorkerId, server_id: ServerId, line: str
    ) -> CommandOutcome:
        self.commands.append((server_id, line))
        return await self._record("command", worker_id, server_id)

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        self.hydrate_timeouts.append(timeout_seconds)
        return await self._record("hydrate", worker_id, server_id)

    def hydrate_timeout_seconds(self) -> float:
        return self._hydrate_timeout_seconds

    def snapshot_timeout_seconds(self) -> float:
        return 600.0

    def command_expiry_margin_seconds(self) -> float:
        return EXPIRY_MARGIN_SECONDS

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        return await self._record("snapshot", worker_id, server_id)

    async def read_file(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        return await self._record("read_file", worker_id, server_id)

    async def edit_file(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        rel_path: str,
        content: bytes,
    ) -> CommandOutcome:
        return await self._record("edit_file", worker_id, server_id)

    async def list_files(
        self, *, worker_id: WorkerId, server_id: ServerId, rel_path: str
    ) -> CommandOutcome:
        return await self._record("list_files", worker_id, server_id)


class PlacementSequenceControlPlane(FakeControlPlane):
    """A :class:`FakeControlPlane` that places on each Worker of ``places`` in turn.

    The last Worker keeps taking every later placement. ``hydrate_outcomes``
    answers a hydrate per Worker, so a test can have one Worker refuse it and see
    where the next placement lands. The fake reads the dict, and
    ``connected``, on every call, so a test can change a Worker's answer or take it
    offline between ticks.
    """

    def __init__(
        self,
        *,
        places: list[WorkerId],
        hydrate_outcomes: dict[WorkerId, CommandOutcome],
        connected: dict[WorkerId, bool] | None = None,
        unavailable_kinds: set[str] | None = None,
    ) -> None:
        super().__init__(
            place_to=places[0],
            connected=connected,
            unavailable_kinds=unavailable_kinds,
        )
        self._next_places = places[1:]
        self._hydrate_outcomes = hydrate_outcomes

    async def place(
        self,
        *,
        server_id: ServerId,
        memory_limit_mb: int | None = None,
        committed_by_worker: dict[WorkerId, CommittedResources] | None = None,
        pinned_worker_id: WorkerId | None = None,
        preferred_worker_id: WorkerId | None = None,
    ) -> WorkerId | PinnedWorkerState | NoWorkerState:
        chosen = await super().place(
            server_id=server_id,
            memory_limit_mb=memory_limit_mb,
            committed_by_worker=committed_by_worker,
            pinned_worker_id=pinned_worker_id,
            preferred_worker_id=preferred_worker_id,
        )
        if self._next_places:
            self._place_to = self._next_places.pop(0)
        return chosen

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        outcome = await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )
        return self._hydrate_outcomes.get(worker_id, outcome)


class FakeBackupArchiveStore(BackupArchiveStore):
    """In-memory backup-archive seam for the backup use-case tests.

    Records every operation and tracks the archives that "exist" so a test can
    assert create -> ref, restore-of-known-ref, idempotent delete, and the
    delete-ordering (archive removed before the metadata row).
    ``create_from_current`` writes an archive under the caller-provided
    ``storage_ref``; ``missing`` makes the next create raise the no-working-set
    error.
    """

    def __init__(self, *, missing: bool = False, pack_fails: bool = False) -> None:
        self._missing = missing
        # When set, ``prune_to_final_snapshot`` raises so a test can assert the
        # DeleteServer pack is fail-closed.
        self.pack_fails = pack_fails
        # Optional hook fired during the (potentially long) pack, so a test can simulate
        # a server start landing in the DeleteServer pack window.
        self.on_prune: Callable[[], None] | None = None
        self.pruned: list[ServerId] = []
        self.archives: set[str] = set()
        # Bytes per stored archive, so open/store/size round-trip in tests.
        self.bytes_by_ref: dict[str, bytes] = {}
        self.created: list[ServerId] = []
        self.restored: list[tuple[ServerId, str]] = []
        # restore calls with their force flag.
        self.restore_calls: list[tuple[ServerId, str, bool]] = []
        # refs whose extracted working set is structurally corrupt: without force the
        # restore raises BackupCorruptError; with force it publishes and reports
        # corruption. ``corrupt_count`` is the count carried on the error.
        self.corrupt_refs: set[str] = set()
        self.corrupt_count = 1
        # refs whose stored archive cannot be streamed back in full: the sweep probe and
        # restore raise BackupUnreadableError. Distinct from ``corrupt_refs``: the bytes
        # are gone, not the world.
        self.unreadable_refs: set[str] = set()
        # refs whose probe hits a backend outage: the probe and the size HEAD raise
        # BackupStorageUnavailableError, which is a verdict about the STORE, not about
        # the archive, so no caller may classify the row from it.
        self.unavailable_refs: set[str] = set()
        # The sweep's snapshot fsck: corrupt-region count of each server's published
        # ``current``; a server absent here has no published snapshot, so
        # ``check_current_health`` reports NOT_PUBLISHED (nothing to fsck).
        self.current_corrupt: dict[ServerId, int] = {}
        # Cleared to model a backend that examines no snapshot at rest: the
        # object adapter has no local working set to walk, so every server reports
        # NOT_EXAMINED regardless of ``current_corrupt``.
        self.examines_snapshots = True
        self.deleted: list[tuple[ServerId, str]] = []
        # Ordered log of the archive deletions, in the same shape
        # FakeLifecycleLock records: aliasing this onto a lock's ``events``
        # puts both fakes on one timeline, so a test can assert a deletion
        # happened strictly between acquire and release.
        self.events: list[tuple[ServerId, str]] = []
        self.stored: list[ServerId] = []
        # storage_refs that ``size`` was called for, so a test can assert the lazy size
        # backfill only calls per NULL row and not again once the row's size is
        # persisted.
        self.size_calls: list[str] = []
        # When set, ``size`` raises this instead of returning a size, so a test can
        # assert what the backfill tolerates: a store outage fails the read, and only a
        # missing archive leaves the row NULL.
        self.size_error: Exception | None = None
        # What ``list_archives`` lists: each server's archives with
        # their store times. ``delete`` removes an archive from it too, and a
        # server in ``list_errors`` fails its listing with that error.
        self.archive_times: dict[ServerId, dict[str, dt.datetime]] = {}
        self.list_errors: dict[ServerId, Exception] = {}
        # The archive ``record_kept_archive`` recorded for each server.
        # ``list_stored_servers`` lists no server: the deleted servers'
        # pass is exercised over the real adapters.
        self.kept: dict[ServerId, str | None] = {}
        # The store generation ``current_generation`` reads. A test
        # moves it to model a publish or an at-rest write between two backups.
        self.generation = 1
        self._counter = 0

    async def current_generation(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> int:
        return self.generation

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        self.events.append((server_id, "create-archive"))
        if self._missing:
            raise BackupNotFoundError(str(server_id.value))
        self.archives.add(storage_ref)
        self.bytes_by_ref[storage_ref] = b"archive-bytes"
        self.created.append(server_id)

    async def list_archive_refs(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[str]:
        return sorted(self.archives)

    async def list_archives(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[StoredArchive]:
        if server_id in self.list_errors:
            raise self.list_errors[server_id]
        return [
            StoredArchive(storage_ref=ref, modified_at=at)
            for ref, at in sorted(self.archive_times.get(server_id, {}).items())
        ]

    async def record_kept_archive(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        storage_ref: str | None,
    ) -> None:
        self.kept[server_id] = storage_ref

    async def list_stored_servers(self) -> list[StoredServer]:
        return []

    async def restore(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        storage_ref: str,
        force: bool = False,
        fence: Callable[[], Awaitable[None]] | None = None,
        check_properties: Callable[[bytes | None], Awaitable[None]] | None = None,
    ) -> int:
        self.events.append((server_id, "restore"))
        if storage_ref not in self.archives:
            raise BackupNotFoundError(storage_ref)
        self.restore_calls.append((server_id, storage_ref, force))
        if storage_ref in self.unreadable_refs:
            raise BackupUnreadableError(storage_ref)
        if storage_ref in self.corrupt_refs and not force:
            raise BackupCorruptError(storage_ref, corrupt_count=self.corrupt_count)
        # The fence comes after the refusals and right before the publish, as in
        # the real store.
        if fence is not None:
            await fence()
        self.restored.append((server_id, storage_ref))
        return self.corrupt_count if storage_ref in self.corrupt_refs else 0

    async def check_backup_health(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        if storage_ref not in self.archives:
            raise BackupNotFoundError(storage_ref)
        if storage_ref in self.unreadable_refs:
            raise BackupUnreadableError(storage_ref)
        if storage_ref in self.unavailable_refs:
            raise BackupStorageUnavailableError(storage_ref)
        return self.corrupt_count if storage_ref in self.corrupt_refs else 0

    async def check_current_health(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> int | SnapshotScan:
        if not self.examines_snapshots:
            return SnapshotScan.NOT_EXAMINED
        corrupt = self.current_corrupt.get(server_id)
        return SnapshotScan.NOT_PUBLISHED if corrupt is None else corrupt

    async def delete(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        self.events.append((server_id, "delete-archive"))
        self.archives.discard(storage_ref)
        self.archive_times.get(server_id, {}).pop(storage_ref, None)
        self.bytes_by_ref.pop(storage_ref, None)
        self.deleted.append((server_id, storage_ref))

    async def prune_to_final_snapshot(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        # The DeleteServer reclaim path. ``pack_fails`` makes it raise so a test can
        # assert the delete aborts with the working set intact.
        self.events.append((server_id, "prune-final"))
        if self.pack_fails:
            raise RuntimeError("pack failed")
        # The fence comes after the pack and before anything is removed, as in the
        # real store.
        if fence is not None:
            await fence()
        if self.on_prune is not None:
            self.on_prune()
        self.pruned.append(server_id)

    async def open(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        storage_ref: str,
        byte_range: tuple[int, int] | None = None,
    ) -> AsyncIterator[bytes]:
        if storage_ref not in self.archives:
            raise BackupNotFoundError(storage_ref)
        data = self.bytes_by_ref[storage_ref]
        if byte_range is not None:
            # The inclusive (first, last) pair the real adapters read.
            first, last = byte_range
            data = data[first : last + 1]
        yield data

    async def store(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        stream: AsyncIterator[bytes],
        storage_ref: str,
    ) -> None:
        self.events.append((server_id, "store-archive"))
        data = b"".join([chunk async for chunk in stream])
        self.archives.add(storage_ref)
        self.bytes_by_ref[storage_ref] = data
        self.stored.append(server_id)

    async def size(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        self.size_calls.append(storage_ref)
        if self.size_error is not None:
            raise self.size_error
        if storage_ref in self.unavailable_refs:
            raise BackupStorageUnavailableError(storage_ref)
        if storage_ref not in self.archives:
            raise BackupNotFoundError(storage_ref)
        return len(self.bytes_by_ref[storage_ref])


class HangingSizeStore(FakeBackupArchiveStore):
    """A :class:`FakeBackupArchiveStore` whose ``size`` probe hangs.

    ``size`` is the storage HEAD, which can take as long as the store's timeouts
    and retries allow. Each call sets ``probing`` and then waits for ``release``
    before answering, so a test can look at what the caller holds while it waits.
    """

    def __init__(self) -> None:
        super().__init__()
        self.probing = asyncio.Event()
        self.release = asyncio.Event()

    async def size(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        self.probing.set()
        await self.release.wait()
        return await super().size(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


class FakeCatalogProvider(CatalogProvider):
    """In-memory :class:`CatalogProvider` double for catalog use-case tests.

    Stores projects, versions, and downloadable file bytes. Search returns all
    seeded projects (no actual text matching). ``unavailable`` makes every call
    raise :class:`CatalogUpstreamFailedError`.
    """

    def __init__(self, *, unavailable: bool = False) -> None:
        self.projects: dict[str, CatalogProject] = {}
        self.versions: dict[str, list[CatalogVersion]] = {}
        self.file_bytes: dict[str, bytes] = {}
        # Records each download_file URL so a test can assert the download cache
        # skipped an HTTP fetch for an already-cached Modrinth version.
        self.downloads: list[str] = []
        self._unavailable = unavailable

    def seed_project(
        self,
        project: CatalogProject,
        versions: list[CatalogVersion] | None = None,
    ) -> None:
        self.projects[project.project_id] = project
        self.projects[project.slug] = project
        if versions:
            self.versions.setdefault(project.project_id, []).extend(versions)
            self.versions.setdefault(project.slug, []).extend(versions)

    def seed_file(self, url: str, content: bytes) -> None:
        self.file_bytes[url] = content

    async def search(
        self,
        *,
        query: str,
        loader: str,
        game_versions: list[str],
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogSearchResponse:
        from mc_server_dashboard_api.servers.domain.errors import (
            CatalogUpstreamFailedError,
        )

        if self._unavailable:
            raise CatalogUpstreamFailedError("fake unavailable")
        # Deduplicate by project_id (seeded twice: by id and slug).
        seen: set[str] = set()
        hits: list[CatalogSearchResult] = []
        for project in self.projects.values():
            if project.project_id in seen:
                continue
            seen.add(project.project_id)
            hits.append(
                CatalogSearchResult(
                    project_id=project.project_id,
                    slug=project.slug,
                    title=project.title,
                    description=project.description,
                    author=project.author or "",
                    icon_url=project.icon_url,
                    downloads=project.downloads,
                    categories=project.categories,
                    latest_game_versions=project.game_versions,
                )
            )
        page = hits[offset : offset + limit]
        return CatalogSearchResponse(
            hits=page, total_hits=len(hits), offset=offset, limit=limit
        )

    async def search_modpacks(
        self,
        *,
        query: str,
        loaders: list[str],
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogSearchResponse:
        """Answer as :meth:`search` does: every seeded project."""
        return await self.search(
            query=query, loader="", game_versions=[], limit=limit, offset=offset
        )

    async def get_project(self, project_id_or_slug: str) -> CatalogProject:
        from mc_server_dashboard_api.servers.domain.errors import (
            CatalogProjectNotFoundError,
            CatalogUpstreamFailedError,
        )

        if self._unavailable:
            raise CatalogUpstreamFailedError("fake unavailable")
        project = self.projects.get(project_id_or_slug)
        if project is None:
            raise CatalogProjectNotFoundError(project_id_or_slug)
        return project

    async def versions_by_sha512(
        self, sha512s: list[str]
    ) -> dict[str, CatalogFileMatch]:
        """Answer each hash with the seeded version holding a file with that
        SHA-512, and that file. A hash no seeded file has is left out."""
        from mc_server_dashboard_api.servers.domain.errors import (
            CatalogUpstreamFailedError,
        )

        if self._unavailable:
            raise CatalogUpstreamFailedError("fake unavailable")
        wanted = set(sha512s)
        found: dict[str, CatalogFileMatch] = {}
        # Each project is seeded under its id and its slug; its id keys both.
        for project_id in {p.project_id for p in self.projects.values()}:
            for version in self.versions.get(project_id, []):
                for file in version.files:
                    if file.sha512 in wanted:
                        found[file.sha512] = CatalogFileMatch(
                            project_id=project_id, version=version, file=file
                        )
        return found

    async def get_projects(self, project_ids: list[str]) -> dict[str, CatalogProject]:
        """Answer each seeded project under its id, with no author, as the
        adapter does. An id no project has is left out."""
        from mc_server_dashboard_api.servers.domain.errors import (
            CatalogUpstreamFailedError,
        )

        if self._unavailable:
            raise CatalogUpstreamFailedError("fake unavailable")
        found: dict[str, CatalogProject] = {}
        for project_id in project_ids:
            project = self.projects.get(project_id)
            if project is not None:
                found[project.project_id] = replace(project, author=None)
        return found

    async def list_versions(
        self,
        project_id_or_slug: str,
        *,
        loader: str | None = None,
        game_versions: list[str] | None = None,
    ) -> list[CatalogVersion]:
        from mc_server_dashboard_api.servers.domain.errors import (
            CatalogUpstreamFailedError,
        )

        if self._unavailable:
            raise CatalogUpstreamFailedError("fake unavailable")
        return self.versions.get(project_id_or_slug, [])

    async def latest_versions_by_sha512(
        self, sha512s: list[str], *, loader: str, game_versions: list[str]
    ) -> dict[str, CatalogVersion]:
        """Answer each hash with the first seeded version of the project that
        has a file with that SHA-512, as :meth:`list_versions` answers (no
        filters). A hash no seeded file has is left out."""
        from mc_server_dashboard_api.servers.domain.errors import (
            CatalogUpstreamFailedError,
        )

        if self._unavailable:
            raise CatalogUpstreamFailedError("fake unavailable")
        found: dict[str, CatalogVersion] = {}
        for sha512 in sha512s:
            for versions in self.versions.values():
                if any(f.sha512 == sha512 for v in versions for f in v.files):
                    found[sha512] = versions[0]
                    break
        return found

    async def download_file(self, url: str) -> bytes:
        from mc_server_dashboard_api.servers.domain.errors import (
            CatalogProjectNotFoundError,
            CatalogUpstreamFailedError,
        )

        if self._unavailable:
            raise CatalogUpstreamFailedError("fake unavailable")
        self.downloads.append(url)
        content = self.file_bytes.get(url)
        if content is None:
            raise CatalogProjectNotFoundError(url)
        return content

    async def download_file_to(
        self, url: str, out: BinaryIO, *, max_bytes: int
    ) -> None:
        """Write the seeded bytes, refused past ``max_bytes`` as the adapter
        refuses them."""
        from mc_server_dashboard_api.servers.domain.errors import FileTooLargeError

        content = await self.download_file(url)
        if len(content) > max_bytes:
            raise FileTooLargeError(url)
        out.write(content)


class FakeResourcePackStore(ResourcePackStore):
    """In-memory resource pack blob store for use-case tests.

    ``calls`` records the name of every store operation invoked, so a test can
    assert that a rejected request costs no store round trip at all — each of
    these is an object-storage request on the real adapter.

    ``blobs`` is keyed by ``(pack_id, filename)`` because the adapter keys on
    ``resource-packs/<pack-id>/<filename>``: reading a stored pack under a
    different filename must miss here exactly as it does in production.

    ``modified_at`` is each blob's store time as ``list_entries`` reports it:
    ``put`` stamps it from ``clock``, and a blob seeded straight into ``blobs`` has
    none -- see :data:`_UNSTAMPED_STORE_TIME`.
    """

    def __init__(self, *, clock: Callable[[], dt.datetime] | None = None) -> None:
        self.blobs: dict[tuple[ResourcePackId, str], bytes] = {}
        self.modified_at: dict[tuple[ResourcePackId, str], dt.datetime] = {}
        self.calls: list[str] = []
        self._clock = clock or (lambda: dt.datetime.now(dt.UTC))

    async def put(
        self,
        pack_id: ResourcePackId,
        filename: str,
        stream: AsyncIterator[bytes],
    ) -> None:
        self.calls.append("put")
        data = b"".join([chunk async for chunk in stream])
        self.blobs[(pack_id, filename)] = data
        self.modified_at[(pack_id, filename)] = self._clock()

    def open(self, pack_id: ResourcePackId, filename: str) -> AsyncIterator[bytes]:
        self.calls.append("open")

        async def _gen() -> AsyncIterator[bytes]:
            # Like the adapter, the miss surfaces while streaming, not on open().
            yield self._blob(pack_id, filename)

        return _gen()

    async def delete(self, pack_id: ResourcePackId) -> None:
        self.calls.append("delete")
        # Like the adapter, delete sweeps the whole ``<pack-id>/`` prefix.
        for key in [key for key in self.blobs if key[0] == pack_id]:
            del self.blobs[key]
            self.modified_at.pop(key, None)

    async def size(self, pack_id: ResourcePackId, filename: str) -> int:
        self.calls.append("size")
        return len(self._blob(pack_id, filename))

    async def list_entries(self) -> list[StoredBlob]:
        self.calls.append("list_entries")
        return [
            StoredBlob(
                pack_id=key[0],
                # The adapter's key for the blob; match it.
                key=f"resource-packs/{key[0].value}/{key[1]}",
                size_bytes=len(data),
                modified_at=self.modified_at.get(key, _UNSTAMPED_STORE_TIME),
            )
            for key, data in self.blobs.items()
        ]

    def _blob(self, pack_id: ResourcePackId, filename: str) -> bytes:
        data = self.blobs.get((pack_id, filename))
        if data is None:
            # Like the adapter, the storage error is translated at the seam so no
            # storage type reaches the servers layer.
            # The adapter reports the full object key it missed; match it.
            raise ResourcePackNotFoundError(
                f"resource-packs/{pack_id.value}/{filename}"
            )
        return data


# Store time reported for a blob seeded straight into ``blobs`` without a stamp. Fixed
# and far future so the GC's safety window spares it under *any* clock: a test that
# seeds a blob and forgets the stamp then reddens on the delete it was not asserting,
# instead of passing by accident. Spelled identically in ``tests/storage/fake_s3.py``
# and ``tests/versions/fakes.py``.
_UNSTAMPED_STORE_TIME = dt.datetime(9999, 1, 1, tzinfo=dt.UTC)


class FakePluginCacheStore(PluginCacheStore):
    """In-memory content-addressed plugin cache for use-case tests.

    Keyed by SHA-256 content address. ``puts`` records each ``put`` call (even the
    deduped ones) and ``blobs`` holds the keys actually persisted, so a test can
    assert dedup (a second put of identical bytes does not grow ``blobs``) and the
    download cache (a cached blob short-circuits the HTTP download). ``deleted``
    records each ``delete`` call, including the ones for keys already gone.
    ``opens`` records each ``open`` call, including the ones that go on to miss,
    so a test whose outcome is the same on the cached and the uncached path can
    still pin that the cache was read.
    """

    def __init__(self, *, clock: Callable[[], dt.datetime] | None = None) -> None:
        self.blobs: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.deleted: list[str] = []
        self.opens: list[str] = []
        # Store time per content key, as ``list_entries`` reports it. ``put``
        # stamps it, like the adapter's upload does; the GC tests set it to age
        # a blob past the safety window. A blob seeded straight into ``blobs``
        # has none — see :data:`_UNSTAMPED_STORE_TIME`.
        self.modified_at: dict[str, dt.datetime] = {}
        self._clock = clock or (lambda: dt.datetime.now(dt.UTC))

    async def put(
        self, sha256: str, stream: AsyncIterator[bytes], *, rewrite: bool = False
    ) -> None:
        self.puts.append(sha256)
        data = b"".join([chunk async for chunk in stream])
        if rewrite:
            # Written again, as the adapter uploads it again.
            self.blobs[sha256] = data
            self.modified_at[sha256] = self._clock()
            return
        # Dedup-on-ingest: identical content addresses the same key. The adapter
        # head-checks that key and skips the upload when it is already there, so a
        # re-put leaves the object's ``last_modified`` alone: stamp the first put only.
        self.blobs.setdefault(sha256, data)
        self.modified_at.setdefault(sha256, self._clock())

    def open(self, sha256: str) -> AsyncIterator[bytes]:
        self.opens.append(sha256)

        async def _gen() -> AsyncIterator[bytes]:
            data = self.blobs.get(sha256)
            if data is None:
                # Like the adapter, the miss surfaces while streaming, not on
                # open(), and as the servers-layer error so no storage type
                # reaches the servers layer. The adapter reports
                # the full object key it missed; match it.
                raise PluginCacheBlobNotFoundError(f"plugin-cache/{sha256}")
            yield data

        return _gen()

    async def list_entries(self) -> list[CacheEntry]:
        return [
            CacheEntry(
                sha256=sha,
                size_bytes=len(data),
                modified_at=self.modified_at.get(sha, _UNSTAMPED_STORE_TIME),
            )
            for sha, data in self.blobs.items()
        ]

    async def entry(self, sha256: str) -> CacheEntry | None:
        data = self.blobs.get(sha256)
        if data is None:
            return None
        return CacheEntry(
            sha256=sha256,
            size_bytes=len(data),
            modified_at=self.modified_at.get(sha256, _UNSTAMPED_STORE_TIME),
        )

    async def delete(self, sha256: str) -> None:
        self.deleted.append(sha256)
        self.blobs.pop(sha256, None)
        self.modified_at.pop(sha256, None)


class FakeBedrockTunnelSync(BedrockTunnelSync):
    """Recording :class:`BedrockTunnelSync` double.

    Records ``(server_id, worker_id, bedrock_port, running)`` tuples so a test
    can assert the lifecycle invoked the tunnel sync on the INVALID_STATE and
    confirmed-stop convergence paths.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[ServerId, WorkerId, int | None, bool]] = []

    async def sync_observed(
        self,
        *,
        server_id: ServerId,
        worker_id: WorkerId,
        bedrock_port: int | None,
        running: bool,
    ) -> None:
        self.calls.append((server_id, worker_id, bedrock_port, running))
