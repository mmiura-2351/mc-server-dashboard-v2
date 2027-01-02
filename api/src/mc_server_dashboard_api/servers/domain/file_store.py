"""The servers-side authoritative-file seam (the file layer's view of Storage).

The file use cases must read/edit a *stopped* server's authoritative working set
and manage its file versions (REQUIREMENTS.md Section 6.9, FR-FILE-3) — all Storage
concerns. The servers domain and application may not import the storage context
(import-linter contract), so they depend on this narrow Port; the wiring binds it to a
storage adapter that drives the real :class:`Storage` Port (mirroring the lifecycle
layer's :class:`ControlPlane` seam).

The Port speaks the servers domain's own ids and raises the servers file errors
(:class:`ServerFileNotFoundError`, :class:`InvalidFilePathError`); the adapter
translates the storage ``NotFoundError`` / ``PathTraversalError`` /
``SymlinkRefusedError`` at the seam, so no storage type crosses into the
application layer. The last two both become :class:`InvalidFilePathError`, with the
``symlink_refused`` reason distinguishing a refused path-component symlink from a
traversal escape.

Every method, read or write, raises :class:`ServerFileStorageUnavailableError`
when the store itself could not serve the request. After a write
that says nothing about whether the mutation was applied: it may have been, in
part or in whole. Every write advances the store generation before it changes
anything, so whatever a failed write left in place is at an
advanced generation, and the next start hydrates it rather than letting a Worker
boot an older copy, even when a repeat finds nothing left to write. A caller must
not treat the failure as "nothing happened": a plugin change or removal reads the
working set back to learn what stands, and a file route's
repeat finishes the change or answers a 404 or a 409 that shows what stands.
"""

from __future__ import annotations

import abc
import contextlib
import enum
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import BinaryIO

from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)


@dataclass(frozen=True)
class StreamedContent:
    """The content of an export's entry that is read as the zip is written.

    ``open`` starts the read, and yields ``size`` bytes.
    """

    size: int
    open: Callable[[], AsyncIterator[bytes]]

    def __len__(self) -> int:
        return self.size


# An entry an export adds to the working set's files: its name in the zip, and its bytes
# or where they are read from.
type ExportEntry = tuple[str, bytes | StreamedContent]


class FileEntryKind(enum.Enum):
    """What a listed entry itself is, judged without following a link.

    Only a ``FILE`` can be opened and only a ``DIRECTORY`` browsed into; a running
    server's listing can also hold a ``SYMLINK`` or an ``OTHER`` (FIFO, socket,
    device), which the Worker refuses to read.
    """

    FILE = "file"
    DIRECTORY = "directory"
    SYMLINK = "symlink"
    OTHER = "other"


@dataclass(frozen=True)
class FileEntry:
    """One entry in a directory listing of a server's working set."""

    name: str
    kind: FileEntryKind
    size: int


@dataclass(frozen=True)
class VersionOrigin:
    """Who changed a file away from a retained version, and how.

    ``actor_id`` is the acting user, ``None`` when no user acted; ``operation``
    is the audit operation code of the change.
    """

    actor_id: uuid.UUID | None
    operation: str


@dataclass(frozen=True)
class FileVersion:
    """One retained version of a file: its id, its size in bytes, and the
    origin recorded at its capture, ``None`` when none was."""

    version_id: str
    size: int
    origin: VersionOrigin | None


@dataclass(frozen=True)
class SubtreeExtent:
    """How deep and how long a directory's subtree is.

    ``depth`` is the deepest directory level below the directory, a child
    directory being level 1 (0 when it holds none); ``longest`` is the longest
    path below it, relative to it, in bytes (0 when it is empty).
    """

    depth: int
    longest: int


@dataclass(frozen=True)
class ArchiveTally:
    """How many members an export's zip holds, and their bytes.

    ``size`` is the bytes the members decompress to, as an import counts them.
    """

    members: int
    size: int


class FileSearchView(abc.ABC):
    """What a file search reads (:meth:`FileStore.open_search_view`).

    Each method answers, and raises, as the store's method of its name.
    """

    @abc.abstractmethod
    async def list_dir(self, rel_path: str) -> list[FileEntry]: ...

    @abc.abstractmethod
    async def read_file(self, rel_path: str) -> bytes: ...


class FileStore(abc.ABC):
    """Port: the file layer's seam to the authoritative-copy file store."""

    def open_search_view(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[FileSearchView]:
        """Open a read-only view for a walk that reads thousands of files.

        The default asks this store for each call. An adapter may share what the calls
        have in common.
        """

        return contextlib.nullcontext(_StoreSearchView(self, community_id, server_id))

    @abc.abstractmethod
    def validate_rel_path(self, rel_path: str) -> str:
        """Reject a traversal-unsafe ``rel_path`` at the string level (FR-FILE-4).

        The running branch sends ``rel_path`` to the Worker rather than through
        this seam, so the use case asks the seam to pre-reject a doomed path
        before dispatch. The adapter applies the same string-level rule the
        storage value object enforces, keeping the storage type behind the seam.
        Returns the path as the store resolves it, with ``.`` components and
        redundant separators normalised away (``.`` for the root), so a listing
        can send the Worker the root spelling it accepts.
        Raises :class:`InvalidFilePathError` for a traversal-unsafe path.
        """

    @abc.abstractmethod
    async def read_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        """Read one file from the authoritative ``current/`` (FR-FILE-1).

        Raises :class:`ServerFileNotFoundError` for a missing path and
        :class:`InvalidFilePathError` for a traversal-unsafe one (FR-FILE-4).
        With ``max_bytes``, a file larger than that is :class:`FileTooLargeError`,
        refused from its stored size before it is read.
        """

    @abc.abstractmethod
    def open_file_stream(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        """Stream one file's bytes from ``current/`` in chunks.

        The bounded-memory read seam for a large single-file download: the bytes
        are yielded incrementally so the whole file is never buffered in RAM
        (unlike :meth:`read_file`, which is the small-edit / base64-payload read).
        Raises :class:`ServerFileNotFoundError` for a missing path and
        :class:`InvalidFilePathError` for a traversal-unsafe one.
        """

    @abc.abstractmethod
    async def list_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileEntry]:
        """Browse a directory in the authoritative ``current/`` (FR-FILE-1).

        ``rel_path == "."`` lists the working-set root. Raises the same errors as
        :meth:`read_file`.
        """

    @abc.abstractmethod
    async def path_exists(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> bool:
        """True if anything already occupies ``rel_path`` at rest.

        The never-clobber pre-check a rename runs on its destination: is this NAME
        taken? Not "is it readable" and not "is it listable" — on a backend with
        symlinks a link occupies its name whatever it points at, and neither a
        read nor a listing of that name returns anything. A probe
        composed from those would report a link's name as free, and the rename
        would then land on the link's target.

        Absent is ``False``, never an error, including for a path no backend can
        name. A traversal-unsafe path is still :class:`InvalidFilePathError`.
        """

    @abc.abstractmethod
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
        """Edit one file in ``current/``, retaining the prior version (FR-FILE-3).

        ``content`` is the file's bytes, or a binary file read once, from where it
        stands to its end, a chunk at a time. The retained version
        records ``origin`` when one is given. ``keep_version=False`` retains none,
        for a managed plugin jar.
        """

    @abc.abstractmethod
    async def retain_if_changed(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
    ) -> str | None:
        """Retain the current authoritative bytes as a version, deduped.

        Captures the file's current ``current/`` content into the version ring the
        same way an at-rest edit's retain-before-overwrite does, and as there
        **skips the capture when those bytes equal the newest retained version**.
        A running edit snapshots the frozen authoritative copy before each edit;
        this dedup stops repeated identical snapshots from churning the bounded
        ring and evicting genuinely distinct at-rest versions.

        A missing authoritative copy (a file created while running) is a no-op:
        there is nothing to retain. Unlike :meth:`write_file`, this never mutates
        ``current/``. Returns the id of the version it captured, ``None`` when it
        captured none; the capture records no origin (:meth:`record_origin`).
        Raises :class:`InvalidFilePathError` for a traversal-unsafe path.
        """

    @abc.abstractmethod
    async def record_origin(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin,
    ) -> None:
        """Record ``origin`` on a version :meth:`retain_if_changed` captured.

        A running edit records its user only once the Worker has accepted the
        edit, so a refused one names no user on the version. A
        version the ring no longer holds (pruned at retention 0) gets none.
        """

    @abc.abstractmethod
    async def delete_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        """Delete one file from ``current/``, retaining the prior content.

        The retained version records ``origin`` when one is given;
        ``keep_version=False`` retains none, for a managed plugin jar. Raises
        :class:`ServerFileNotFoundError` for a missing path and
        :class:`InvalidFilePathError` for a traversal-unsafe one.
        """

    @abc.abstractmethod
    async def delete_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        """Recursively delete a directory subtree from ``current/``.

        No per-file version capture (the Storage Port contract); whole-subtree
        recovery is the backups' job. Raises the same errors as :meth:`delete_file`.
        """

    @abc.abstractmethod
    async def rename_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        """Rename/move a single file within ``current/``.

        Atomic on fs; a copy then a delete on object storage, which is not.

        No version capture on either side: the bytes are unchanged by a rename,
        so retaining versions would waste storage. The caller's content-addressed
        cache (plugin JARs) or backups cover recovery. Raises
        :class:`ServerFileNotFoundError` for a missing source file. A file already
        at ``to_path`` is replaced; a directory there raises
        :class:`FileAlreadyExistsError`.
        """

    @abc.abstractmethod
    async def rename_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        """Rename/move a directory within ``current/``.

        Atomic on fs. Not atomic on object storage, which copies every object and
        then deletes the originals.

        No per-file version capture (the Storage Port contract); whole-subtree
        recovery is the backups' job. Raises :class:`ServerFileNotFoundError`
        for a missing source directory. Unlike :meth:`rename_file`, it never
        replaces: any entry already at ``to_path`` raises
        :class:`FileAlreadyExistsError` with nothing moved.
        """

    @abc.abstractmethod
    async def subtree_extent(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_depth: int,
    ) -> SubtreeExtent:
        """Measure the subtree of the directory ``rel_path`` in ``current/``.

        What a directory rename judges the names it creates by. Only ``rel_path``
        is resolved; the names below are measured as stored, whatever they hold,
        so one no path can spell does not fail the measure. No name more than
        ``max_depth`` levels below is measured: a subtree that reaches that level
        answers it as its ``depth``. Raises :class:`ServerFileNotFoundError` for a
        path that is not a directory, :class:`InvalidFilePathError` for a
        traversal-unsafe one and :class:`ServerFileStorageUnavailableError` for a
        transient store fault.
        """

    @abc.abstractmethod
    async def make_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        """Create an (empty) directory in ``current/``.

        Observably the same on every backend: the new directory shows up in its parent's
        listing, lists as ``[]`` rather than a miss, and occupies its name for
        :meth:`path_exists`. Only the realization differs — fs materializes a real empty
        directory, while object storage (which has no real directories, just shared
        key-prefixes) writes a zero-byte ``.dir`` marker to anchor the prefix, filtered
        back out of the listed level. Idempotent. Raises :class:`InvalidFilePathError`
        for a traversal-unsafe path and :class:`ServerFileNotFoundError` when no working
        set has been published yet (neither backend has a live ``current/`` to create it
        in).
        """

    @abc.abstractmethod
    def download_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        """Stream a zip of a directory subtree of the authoritative ``current/``.

        Used by the directory-download branch. The zip is generated
        incrementally so peak memory is bounded by one in-flight file plus the
        stream buffer, never the whole subtree. ``rel_path == "."`` zips the
        working-set root. Raises :class:`ServerFileNotFoundError` for a missing
        directory and :class:`InvalidFilePathError` for a traversal-unsafe one. A file
        deleted during the walk is left out, but a delete of the server that pruned
        the working set is :class:`ServerFileNotFoundError` too, raised once the last
        file is read and before the zip's central directory.
        """

    @abc.abstractmethod
    def export_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        extra: Sequence[ExportEntry],
    ) -> AsyncIterator[bytes]:
        """Stream a zip of a subtree plus the ``extra`` entries.

        Like :meth:`download_dir` (same incremental, bounded-memory streaming sink),
        but each entry in ``extra`` is appended to the zip after the subtree's files,
        a :class:`StreamedContent` read a chunk at a time as it is written. The
        whole-server export uses this to carry an ``export_metadata.json`` descriptor
        and the client-only mods' jars alongside the working set in one stream.
        A member the import would refuse or never publish is left out, with a
        warning logged: one at, or under, a working-set root name
        carrying the Worker's generation-marker prefix, and one at the name of an
        ``extra`` entry. Raises the same errors as :meth:`download_dir`.
        """

    @abc.abstractmethod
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
        """Count what :meth:`export_dir` with these arguments would zip.

        The export's own walk, over listings only, with no file read: each file
        it would write counts at the size its listing gives, and each ``extra``
        entry at its own. The count stops at the first member that takes it
        past ``max_members`` or ``max_bytes``, so a tally within both is exact,
        and one past either is past it by that member. A file the export only
        finds unreadable when it reads it, a link an older fs store holds or a
        name with a C0 control character, is counted. Raises what
        :meth:`export_dir` raises before its first byte.
        """

    @abc.abstractmethod
    async def list_versions(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileVersion]:
        """List retained prior versions of a file, newest-first (file:history)."""

    @abc.abstractmethod
    async def read_version(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        max_bytes: int | None = None,
    ) -> bytes:
        """Read a specific retained version's bytes (preview before rollback).

        Raises :class:`ServerFileNotFoundError` for an unknown path/version,
        :class:`InvalidFilePathError` for a traversal-unsafe path, and
        :class:`InvalidVersionIdError` for a malformed ``version_id``. With
        ``max_bytes``, a version larger than that is :class:`FileTooLargeError`,
        as :meth:`read_file` refuses a file.
        """

    @abc.abstractmethod
    async def rollback(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin | None = None,
    ) -> None:
        """Restore a file to a retained version (file:rollback, FR-FILE-3).

        The content it replaces is retained with ``origin`` recorded. Raises
        :class:`ServerFileNotFoundError` for an unknown path/version,
        :class:`InvalidVersionIdError` for a malformed ``version_id``, and
        :class:`FileAlreadyExistsError` when a file now occupies a component the
        path needs as a directory.
        """


class _StoreSearchView(FileSearchView):
    def __init__(
        self, store: FileStore, community_id: CommunityId, server_id: ServerId
    ) -> None:
        self._store = store
        self._community_id = community_id
        self._server_id = server_id

    async def list_dir(self, rel_path: str) -> list[FileEntry]:
        return await self._store.list_dir(
            community_id=self._community_id,
            server_id=self._server_id,
            rel_path=rel_path,
        )

    async def read_file(self, rel_path: str) -> bytes:
        return await self._store.read_file(
            community_id=self._community_id,
            server_id=self._server_id,
            rel_path=rel_path,
        )
