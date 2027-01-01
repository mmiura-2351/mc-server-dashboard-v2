"""Storage-backed adapter for the servers :class:`FileStore` seam.

Binds the servers file seam to the real :class:`Storage` Port (its ``FileStore`` /
``FileVersionStore`` slices, STORAGE.md Sections 3.4/3.5). This is an adapter-layer
composition across bounded contexts (mirroring ``FleetControlPlaneAdapter``); the
servers *domain* and *application* never import the storage context (import-linter
contract).

The seam translates the storage value objects (``RelPath`` rejects traversal at
construction; ``VersionId`` names a retained version, rejecting a malformed id) and the
storage errors (``NotFoundError`` -> :class:`ServerFileNotFoundError`,
``PathTraversalError`` / ``SymlinkRefusedError`` / ``NameTooLongError`` ->
:class:`InvalidFilePathError`, ``PathOccupiedError`` -> :class:`FileAlreadyExistsError`,
a ``VersionId`` ``ValueError`` -> :class:`InvalidVersionIdError`,
``StorageUnavailableError`` -> :class:`ServerFileStorageUnavailableError`) so no storage
type crosses back into the servers layer. ``NameTooLongError`` and ``PathOccupiedError``
come from mutations only: an over-long destination name is a 422 ``name_too_long``, and
a non-directory blocking a needed path component, a directory at a file rename's
destination, or any entry at a directory rename's destination, is the same 409 the
never-clobber rename returns. A write whose target is a directory
(``PathIsADirectoryError``) is :class:`FileIsADirectoryError`, still a 422
``invalid_path`` on the file routes, so that a start can name it. A read refused past
its cap (``FileTooLargeToReadError``) is :class:`FileTooLargeError`, the 413
``file_too_large`` a running read past the Worker's cap answers.

A store outage (``StorageUnavailableError``) is translated on every method that reaches
the store, reads and writes alike. :class:`ServerFileStorageUnavailableError` describes
what a failed operation leaves behind.
"""

from __future__ import annotations

import contextlib
import logging
import posixpath
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Sequence
from typing import BinaryIO

from mc_server_dashboard_api.servers.domain.errors import (
    FileAlreadyExistsError,
    FileIsADirectoryError,
    FileTooLargeError,
    InvalidFilePathError,
    InvalidVersionIdError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    ArchiveTally,
    ExportEntry,
    FileEntry,
    FileEntryKind,
    FileSearchView,
    FileStore,
    FileVersion,
    StreamedContent,
    SubtreeExtent,
    VersionOrigin,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)
from mc_server_dashboard_api.shielded_cleanup import shielded_cleanup
from mc_server_dashboard_api.storage.domain.errors import (
    FileTooLargeToReadError,
    NameTooLongError,
    NotFoundError,
    PathIsADirectoryError,
    PathOccupiedError,
    PathTraversalError,
    StorageUnavailableError,
    SymlinkRefusedError,
)
from mc_server_dashboard_api.storage.domain.port import (
    DirEntry,
    SearchView,
    Storage,
    WorkingSetView,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    RelPath,
    VersionId,
    is_reserved_root_member,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    VersionOrigin as StorageVersionOrigin,
)

_LOG = logging.getLogger(__name__)

# The ways Storage refuses a path outright (as opposed to missing it). Caught as one
# tuple everywhere so no call site can handle the escape and forget the symlink refusal
# — the drift that would leave a raw storage error crossing back into the servers layer
# as a 500. A mutation's over-long DESTINATION name joins them: it is a refused path
# too, distinguished only by its 422 reason, and the reads that also catch this tuple
# never raise it (an over-long read is a miss), so folding it in here refuses it from
# every mutation without a per-method except.
_PATH_REFUSED = (PathTraversalError, SymlinkRefusedError, NameTooLongError)

# A non-directory occupying a path component a mutation needs, a directory at a file
# rename's destination, or any entry at a directory rename's destination. Mapped to the
# 409 the never-clobber rename returns, so a mutation blocked by an entry in the way
# answers the same conflict as one blocked by an existing destination.
_PATH_CONFLICT = (PathOccupiedError,)


def _refused(rel_path: str, exc: Exception) -> InvalidFilePathError:
    """Translate a Storage path refusal, keeping the reasons distinguishable.

    A symlink at any path component carries the ``symlink_refused`` reason the Worker's
    running path answers with, so the browser shows one sentence —
    ``files.error.symlinkRefused`` — whether the server is at rest or running. An
    over-long destination name is ``name_too_long``. A genuine escape keeps the default
    ``invalid_path``.
    """

    if isinstance(exc, SymlinkRefusedError):
        return InvalidFilePathError(rel_path, reason="symlink_refused")
    if isinstance(exc, NameTooLongError):
        return InvalidFilePathError(rel_path, reason="name_too_long")
    return InvalidFilePathError(rel_path)


async def _aclose(stream: AsyncIterator[object]) -> None:
    """Close a stream this seam opened, now rather than at garbage collection.

    ``async for`` does not forward a close to the iterator it drives, so a seam
    generator that merely delegates leaves the Storage stream underneath it — and the
    reader lease and client that stream holds — alive until the interpreter finalizes
    it. Every delegating generator below closes what it opened through this.

    Shielded, because that close also runs when a download is cancelled mid-read: inside
    an already-cancelled scope every further ``await`` is cancelled again, and a close
    abandoned halfway releases nothing. The shield has a budget, so a close that never
    completes cannot hold the download's task for good.
    """

    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        with shielded_cleanup(f"closing {stream!r}"):
            await aclose()


def _is_utf8(name: str) -> bool:
    """Whether ``name`` is UTF-8 text: a name that is not holds a surrogate
    escape for each byte outside a valid UTF-8 sequence."""

    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _needs_zip64(size: int) -> bool:
    """Whether a member of ``size`` bytes, as listed, is written in zip64 form.

    ``zipfile`` writes a streamed member without zip64 unless asked, and refuses it at
    its close once its size, or its size deflated, passes ``zipfile.ZIP64_LIMIT`` (2 GiB
    less a byte). By then the response is under way, so the refusal would break the zip
    off. Deflate makes incompressible data a little longer, so a member is given the
    margin ``zipfile`` gives one whose size it knows: a twentieth.
    """

    return size * 1.05 > zipfile.ZIP64_LIMIT


def _left_out_of_export(
    rel_path: str, arcname: str, extra: Sequence[ExportEntry]
) -> str | None:
    """Why an export leaves the walked member ``arcname`` out, or ``None``.

    An export is a working set for an import to publish as a new server, so it
    carries no member that import refuses or never publishes:

    - one at, or under, a root name carrying the Worker's generation-marker
      prefix: the import refuses the whole archive over it, and a restore drops
      it, as this does. The rule is the restore's, on the member's path from the
      working-set root, so the same name deeper in the tree stays.
    - one at the name of an ``extra`` entry, the export's own descriptor or a
      client-only mod's jar: the zip would hold two members of that name, and the
      import reads the export's own and publishes neither.
    """

    if is_reserved_root_member(posixpath.join(rel_path, arcname)):
        return "the reserved generation-marker name .mcsd_generation*"
    if any(name == arcname for name, _content in extra):
        return "the name of an entry the export writes itself"
    return None


async def _check_zip_root(
    view: WorkingSetView, server_id: ServerId, rel_path: str
) -> None:
    """Refuse a zip of a directory the pinned ``view`` does not list.

    Checked through the PINNED view so the check and the walk see the same snapshot.
    """

    try:
        await view.list_dir(_rel_path(rel_path))
    except _PATH_REFUSED as exc:
        raise _refused(rel_path, exc) from exc
    except NotFoundError as exc:
        raise ServerFileNotFoundError(str(server_id.value)) from exc


def _scope(
    community_id: CommunityId, server_id: ServerId
) -> tuple[StorageCommunityId, StorageServerId]:
    return (
        StorageCommunityId(community_id.value),
        StorageServerId(server_id.value),
    )


def _rel_path(raw: str) -> RelPath:
    # RelPath construction enforces the string-level traversal rules (absolute /
    # ".." rejection); surface a rejection as the servers file error.
    try:
        return RelPath(raw)
    except PathTraversalError as exc:
        raise InvalidFilePathError(raw) from exc


def _version_id(raw: str) -> VersionId:
    # VersionId construction enforces the retained-version id charset
    # ([a-zA-Z0-9_-]); a malformed id raises a plain ValueError, surfaced as the
    # servers file error so a bad client-supplied version id is a 422, not a 500.
    try:
        return VersionId(raw)
    except ValueError as exc:
        raise InvalidVersionIdError(raw) from exc


def _storage_origin(origin: VersionOrigin | None) -> StorageVersionOrigin | None:
    if origin is None:
        return None
    return StorageVersionOrigin(actor_id=origin.actor_id, operation=origin.operation)


@contextlib.contextmanager
def _seam_errors(server_id: ServerId, rel_path: str) -> Iterator[None]:
    """Raise a storage error of a read or a listing as the servers file error."""

    try:
        yield
    except StorageUnavailableError as exc:
        raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
    except _PATH_REFUSED as exc:
        raise _refused(rel_path, exc) from exc
    except NotFoundError as exc:
        raise ServerFileNotFoundError(str(server_id.value)) from exc


def _file_entries(entries: list[DirEntry]) -> list[FileEntry]:
    # The store reports a directory or not. It takes in plain files and directories
    # only (STORAGE.md Section 8), so "not" is a file; a link an older fs store
    # still holds is listed as one.
    return [
        FileEntry(
            name=entry.name,
            kind=FileEntryKind.DIRECTORY if entry.is_dir else FileEntryKind.FILE,
            size=entry.size,
        )
        for entry in entries
    ]


class _StorageSearchView(FileSearchView):
    def __init__(self, view: SearchView, server_id: ServerId) -> None:
        self._view = view
        self._server_id = server_id

    async def list_dir(self, rel_path: str) -> list[FileEntry]:
        with _seam_errors(self._server_id, rel_path):
            return _file_entries(await self._view.list_dir(_rel_path(rel_path)))

    async def read_file(self, rel_path: str) -> bytes:
        with _seam_errors(self._server_id, rel_path):
            return await self._view.read_file(_rel_path(rel_path))


class StorageFileStoreAdapter(FileStore):
    """Bind the servers file seam to the Storage file/version slices."""

    def __init__(self, *, storage: Storage) -> None:
        self._storage = storage

    def validate_rel_path(self, rel_path: str) -> str:
        # Apply the storage string-level traversal rule (RelPath construction)
        # at the seam, so the running branch can pre-reject without importing
        # the storage value object into the servers layer.
        return _rel_path(rel_path).value

    async def read_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        community, server = _scope(community_id, server_id)
        try:
            return await self._storage.read_file(
                community, server, _rel_path(rel_path), max_bytes=max_bytes
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc
        except FileTooLargeToReadError as exc:
            raise FileTooLargeError(str(exc)) from exc

    def open_file_stream(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        # Stream the storage per-file read seam, translating the storage errors at the
        # seam. The errors surface lazily (the Storage stream resolves + locates the
        # file on first iteration), so the translation wraps the iteration, mirroring
        # read_file's mapping.
        return self._open_file_stream_gen(community_id, server_id, rel_path)

    async def _open_file_stream_gen(
        self, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        community, server = _scope(community_id, server_id)
        stream: AsyncIterator[bytes] | None = None
        try:
            stream = self._storage.open_file_stream(
                community, server, _rel_path(rel_path)
            )
            async for chunk in stream:
                yield chunk
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc
        finally:
            if stream is not None:
                await _aclose(stream)

    async def list_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileEntry]:
        community, server = _scope(community_id, server_id)
        try:
            entries = await self._storage.list_dir(
                community, server, _rel_path(rel_path)
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc
        return _file_entries(entries)

    @contextlib.asynccontextmanager
    async def open_search_view(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> AsyncIterator[FileSearchView]:
        with _seam_errors(server_id, "."):
            async with self._storage.open_search_view(
                *_scope(community_id, server_id)
            ) as view:
                yield _StorageSearchView(view, server_id)

    async def path_exists(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> bool:
        community, server = _scope(community_id, server_id)
        try:
            return await self._storage.path_exists(
                community, server, _rel_path(rel_path)
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc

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
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.write_file(
                community,
                server,
                _rel_path(rel_path),
                content,
                origin=_storage_origin(origin),
                keep_version=keep_version,
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except PathIsADirectoryError as exc:
            raise FileIsADirectoryError(rel_path) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except _PATH_CONFLICT as exc:
            raise FileAlreadyExistsError(rel_path) from exc

    async def retain_if_changed(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
    ) -> str | None:
        community, server = _scope(community_id, server_id)
        try:
            captured = await self._storage.retain_file_version(
                community, server, _rel_path(rel_path)
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        return None if captured is None else captured.value

    async def record_origin(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin,
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.record_file_version_origin(
                community,
                server,
                _rel_path(rel_path),
                VersionId(version_id),
                StorageVersionOrigin(
                    actor_id=origin.actor_id, operation=origin.operation
                ),
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc

    async def delete_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.delete_file(
                community,
                server,
                _rel_path(rel_path),
                origin=_storage_origin(origin),
                keep_version=keep_version,
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc

    async def delete_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.delete_dir(community, server, _rel_path(rel_path))
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc

    async def rename_file(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.rename_file(
                community, server, _rel_path(from_path), _rel_path(to_path)
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(from_path, exc) from exc
        except _PATH_CONFLICT as exc:
            raise FileAlreadyExistsError(to_path) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc

    async def rename_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.rename_dir(
                community, server, _rel_path(from_path), _rel_path(to_path)
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(from_path, exc) from exc
        except _PATH_CONFLICT as exc:
            raise FileAlreadyExistsError(to_path) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc

    async def subtree_extent(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        max_depth: int,
    ) -> SubtreeExtent:
        community, server = _scope(community_id, server_id)
        try:
            extent = await self._storage.subtree_extent(
                community, server, _rel_path(rel_path), max_depth=max_depth
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc
        return SubtreeExtent(depth=extent.depth, longest=extent.longest)

    async def make_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.make_dir(community, server, _rel_path(rel_path))
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except _PATH_CONFLICT as exc:
            raise FileAlreadyExistsError(rel_path) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc

    def download_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        # Build the zip incrementally over the Storage read stream: walk the subtree via
        # list_dir (cheap listings), then copy each file into its zip entry chunk by
        # chunk, draining the zip's buffer after each chunk. Peak memory is one
        # in-flight chunk plus its just-written zip block — never a whole file or the
        # whole subtree. Storage's per-file stream and list_dir apply the
        # filesystem-level traversal containment, so a hostile symlink inside the tree
        # is refused at the seam and skipped, not zipped.
        return self._download_dir_gen(community_id, server_id, rel_path)

    def export_dir(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        extra: Sequence[ExportEntry],
    ) -> AsyncIterator[bytes]:
        # Same incremental, bounded-memory zip stream as download_dir, with the
        # ``extra`` entries (the client-only mods' jars and the export_metadata.json
        # descriptor) appended after the subtree's files.
        return self._download_dir_gen(community_id, server_id, rel_path, extra=extra)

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
        # The zip's own steps up to its first read: the pinned view, the check of the
        # requested root and the walk, with what the export leaves out left out here
        # too.
        community, server = _scope(community_id, server_id)
        members = len(extra)
        size = sum(len(content) for _name, content in extra)
        try:
            async with self._storage.open_working_set_view(community, server) as view:
                await _check_zip_root(view, server_id, rel_path)
                walk = self._walk_files(view, server_id, rel_path)
                try:
                    async for arcname, _path, file_size in walk:
                        if _left_out_of_export(rel_path, arcname, extra):
                            continue
                        members += 1
                        size += file_size
                        if members > max_members or size > max_bytes:
                            break
                finally:
                    await _aclose(walk)
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        return ArchiveTally(members=members, size=size)

    async def _download_dir_gen(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        *,
        extra: Sequence[ExportEntry] | None = None,
    ) -> AsyncIterator[bytes]:
        # An outage anywhere in the zip — pinning the view, a listing, a member's read —
        # is translated here, once, so no storage type crosses the seam. It still ends
        # the stream: an outage is not the vanished or refused member the walk skips,
        # and a zip silently missing a file would pass for a complete one.
        #
        # Everything the zip opened is closed here, on every way out — exhausted,
        # failed, or closed by the caller mid-member. ``async for`` does not forward a
        # close, so the zip generator is closed explicitly (releasing the view's lease),
        # and then ``owned`` closes the member walk it registered, which closes the
        # member stream that was open.
        async with contextlib.AsyncExitStack() as owned:
            zip_stream = self._zip_dir_gen(
                community_id, server_id, rel_path, extra=extra, owned=owned
            )
            try:
                async for chunk in zip_stream:
                    yield chunk
            except StorageUnavailableError as exc:
                raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
            finally:
                await _aclose(zip_stream)

    async def _zip_dir_gen(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        *,
        extra: Sequence[ExportEntry] | None = None,
        owned: contextlib.AsyncExitStack,
    ) -> AsyncGenerator[bytes, None]:
        community, server = _scope(community_id, server_id)
        sink = _ZipStreamSink()
        # Pin one snapshot for the entire walk via the active-reader lease so a
        # concurrent restore/publish cannot tear the zip mid-stream.
        async with self._storage.open_working_set_view(community, server) as view:
            await _check_zip_root(view, server_id, rel_path)
            # An unseekable sink drives zipfile's streaming mode (data descriptors, no
            # seek-back to patch headers), so each entry's bytes can be flushed out as
            # soon as they are written. Peak memory is one in-flight CHUNK plus its
            # just-written zip block, never a whole member or the whole subtree: each
            # member is read through the Storage per-file stream and copied into the zip
            # chunk-by-chunk.
            with zipfile.ZipFile(
                sink, mode="w", compression=zipfile.ZIP_DEFLATED
            ) as zf:
                members = self._closing_members(
                    view, self._walk_files(view, server_id, rel_path)
                )
                owned.push_async_callback(_aclose, members)
                async for arcname, size, member_stream in members:
                    # Only an export passes ``extra``. Left out before its first
                    # read, so a member it leaves out is never opened.
                    if extra is not None and (
                        reason := _left_out_of_export(rel_path, arcname, extra)
                    ):
                        _LOG.warning(
                            "export: server %s: member %r is left out of the "
                            "archive (%s)",
                            server_id.value,
                            arcname,
                            reason,
                        )
                        continue
                    # A listing describes every dirent, including ones that name
                    # no readable file: a member deleted between the listing and
                    # its read is a miss. Skip that member rather than aborting
                    # the zip — one broken entry must not cost the operator the
                    # whole download. The miss is detected by pulling the FIRST
                    # chunk before the zip member is opened (the Storage stream
                    # locates the file on its first iteration), so a skipped
                    # member never leaves a truncated entry behind in the archive.
                    #
                    # A member the read REFUSES rather than misses — a link out of the
                    # working set, or any symlink dirent, dangling ones included — is
                    # the same unreadable member: a raise would tear the zip mid-stream,
                    # after the response headers are on the wire, and leave the client a
                    # truncated archive. It is skipped, and logged (with the refusal
                    # reason) because unlike a delete race it is a standing
                    # misconfiguration an operator has to go remove. Only the member's
                    # own refusal is skipped; a refused REQUESTED root is refused above,
                    # before the stream starts.
                    stream = member_stream.__aiter__()
                    try:
                        first = await anext(stream)
                    except StopAsyncIteration:
                        first = b""
                    except ServerFileNotFoundError:
                        continue
                    except InvalidFilePathError as exc:
                        _LOG.warning(
                            "dir zip: server %s: member %r under %r is refused "
                            "(%s); skipping",
                            server_id.value,
                            arcname,
                            rel_path,
                            exc.reason,
                        )
                        continue
                    with zf.open(
                        arcname, mode="w", force_zip64=_needs_zip64(size)
                    ) as member:
                        member.write(first)
                        for out in sink.drain():
                            yield out
                        async for chunk in stream:
                            member.write(chunk)
                            for out in sink.drain():
                                yield out
                    for out in sink.drain():
                        yield out
                # A delete prunes the pinned snapshot despite the lease, and the walk
                # skipped each file it removed as if deleted on its own. Asked after
                # the last read and before the central directory, so a zip that lost
                # files to the prune fails rather than ending as a whole one.
                if await view.pruned():
                    raise ServerFileNotFoundError(str(server_id.value))
                for arcname, content in extra or ():
                    if isinstance(content, StreamedContent):
                        entry_stream = content.open()
                        owned.push_async_callback(_aclose, entry_stream)
                        with zf.open(
                            arcname, mode="w", force_zip64=_needs_zip64(content.size)
                        ) as member:
                            async for chunk in entry_stream:
                                member.write(chunk)
                                for out in sink.drain():
                                    yield out
                    else:
                        zf.writestr(arcname, content)
                    for out in sink.drain():
                        yield out
            for out in sink.drain():
                yield out

    async def _closing_members(
        self, view: WorkingSetView, walk: AsyncIterator[tuple[str, str, int]]
    ) -> AsyncIterator[tuple[str, int, AsyncIterator[bytes]]]:
        """Yield the walk's members, each with a stream closed when done with.

        Each file is handed back as the view's per-file stream, so the caller copies it
        into the zip chunk-by-chunk (bounded memory). The zip loop reads a member
        through a stream it may leave early — a skipped member, a failure, or the whole
        download being closed while one is open. When the loop moves on to the next
        member, or this generator is closed, the member's stream (and the client it
        holds) is closed, and so is the walk itself.
        """

        try:
            async for arcname, path, size in walk:
                member_stream = self._view_file_stream(view, path)
                try:
                    yield arcname, size, member_stream
                finally:
                    await _aclose(member_stream)
        finally:
            await _aclose(walk)

    async def _walk_files(
        self, view: WorkingSetView, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[tuple[str, str, int]]:
        """Yield ``(arcname, path, size)`` for every file under ``rel_path``.

        Depth-first. Arcnames are relative to ``rel_path`` so the zip contains the
        subtree itself, not the path leading to it. ``path`` is the file's path in the
        working set, and ``size`` its size as its listing gives it. The walk only lists:
        a file is read by whoever opens it. All listings go through the pinned
        :class:`WorkingSetView` so a concurrent publish cannot tear the walk.
        """

        base = "" if rel_path in ("", ".") else rel_path.rstrip("/")
        stack = [base]
        while stack:
            current = stack.pop()
            # The lease pins the snapshot as a whole, not the subtrees inside it, so a
            # directory listed by its parent can be deleted before the walk descends
            # into it and surface as the modelled miss. Skip it the way a vanished
            # member is skipped rather than tearing the download mid-stream over one
            # directory that went away; the requested root's own existence is checked
            # before the walk starts, so a genuinely missing directory is still a 404.
            #
            # A listed directory the listing then REFUSES rather than misses — a link
            # out of the working set, or one that has become a symlink at all — is
            # skipped too, so the walk treats a refused directory exactly as the caller
            # above treats a refused member. A refused requested root does not reach
            # this loop: the pre-walk check raises for it.
            #
            # So is a directory whose own name no ``RelPath`` can spell, one with a C0
            # control character or DEL: a running server can create one and the snapshot
            # carries it, and ``_rel_path`` refuses it before the listing, as a member's
            # read refuses a file of that name.
            try:
                entries = await view.list_dir(_rel_path(current or "."))
            except (*_PATH_REFUSED, InvalidFilePathError):
                _LOG.warning(
                    "dir zip: server %s: directory %r is refused; skipping",
                    server_id.value,
                    current,
                )
                continue
            except NotFoundError:
                continue
            for entry in entries:
                child = f"{current}/{entry.name}" if current else entry.name
                # A zip member is named in UTF-8, so a name that is not UTF-8 cannot be
                # one. Skip it, a directory with all below it, and log it as a refused
                # member is.
                if not _is_utf8(entry.name):
                    _LOG.warning(
                        "dir zip: server %s: %r under %r is not UTF-8; skipping",
                        server_id.value,
                        child,
                        rel_path,
                    )
                    continue
                if entry.is_dir:
                    stack.append(child)
                    continue
                arcname = child[len(base) + 1 :] if base else child
                yield arcname, child, entry.size

    def _view_file_stream(
        self, view: WorkingSetView, rel_path: str
    ) -> AsyncIterator[bytes]:
        """Wrap :meth:`WorkingSetView.open_file_stream` with error translation."""
        return self._view_file_stream_gen(view, rel_path)

    async def _view_file_stream_gen(
        self, view: WorkingSetView, rel_path: str
    ) -> AsyncIterator[bytes]:
        stream: AsyncIterator[bytes] | None = None
        try:
            stream = view.open_file_stream(_rel_path(rel_path))
            async for chunk in stream:
                yield chunk
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(rel_path)) from exc
        finally:
            if stream is not None:
                await _aclose(stream)

    async def list_versions(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileVersion]:
        community, server = _scope(community_id, server_id)
        try:
            versions = await self._storage.list_file_versions(
                community, server, _rel_path(rel_path)
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc
        return [
            FileVersion(
                version_id=version.version_id.value,
                size=version.size,
                origin=None
                if version.origin is None
                else VersionOrigin(
                    actor_id=version.origin.actor_id,
                    operation=version.origin.operation,
                ),
            )
            for version in versions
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
        community, server = _scope(community_id, server_id)
        try:
            return await self._storage.read_file_version(
                community,
                server,
                _rel_path(rel_path),
                _version_id(version_id),
                max_bytes=max_bytes,
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc
        except FileTooLargeToReadError as exc:
            raise FileTooLargeError(str(exc)) from exc

    async def rollback(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin | None = None,
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.rollback_file(
                community,
                server,
                _rel_path(rel_path),
                _version_id(version_id),
                origin=_storage_origin(origin),
            )
        except StorageUnavailableError as exc:
            raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
        except _PATH_REFUSED as exc:
            raise _refused(rel_path, exc) from exc
        except _PATH_CONFLICT as exc:
            raise FileAlreadyExistsError(rel_path) from exc
        except NotFoundError as exc:
            raise ServerFileNotFoundError(str(server_id.value)) from exc


class _ZipStreamSink:
    """An unseekable byte sink for :class:`zipfile.ZipFile` streaming output.

    ``ZipFile`` treats a sink that is not seekable as a stream: it emits data
    descriptors instead of seeking back to patch each entry's local header, so
    bytes can be flushed out as soon as they are written. The sink buffers what
    ``ZipFile`` writes and hands it off in :meth:`drain`; ``tell`` reports the
    running offset ``ZipFile`` needs for the central directory.
    """

    def __init__(self) -> None:
        self._pending: list[bytes] = []
        self._offset = 0

    def write(self, data: bytes, /) -> int:
        self._pending.append(bytes(data))
        self._offset += len(data)
        return len(data)

    def tell(self) -> int:
        return self._offset

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None

    def seekable(self) -> bool:
        return False

    def drain(self) -> list[bytes]:
        chunks = self._pending
        self._pending = []
        return chunks
