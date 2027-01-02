"""File-management use cases with state branching (REQUIREMENTS.md Section 6.9, 6.10).

These run after the route's authorization dependency admitted the caller, so they assume
an authorized member and only do the file work. Reads and edits branch on server state
per the Section 6.9 table:

- **at rest** (``server.is_at_rest()``: desired=stopped, observed in {stopped, unknown,
  crashed}) → the authoritative Storage copy, through the :class:`FileStore` seam. Edits
  are versioned (FR-FILE-3) and history/rollback act here. An edit also needs the server
  released (``server.is_quiescent()``): while a stop still holds its Worker for the
  final snapshot, that snapshot would publish over the edit, so it is refused 409
  ``server_assigned``.
- **running** (desired=running, observed=running, a worker assigned) → the Worker's live
  working set, through the :class:`ControlPlane` seam's ReadFile/EditFile
  (ARCHITECTURE.md Section 7.2). A running edit first snapshots the authoritative copy
  into a version so it is as recoverable as an at-rest edit (FR-FILE-3). A disconnected
  worker surfaces :class:`WorkerUnavailableError` (the edge returns 503).
- **anything else** (starting/stopping/restarting/crashed, or a desired/observed
  mismatch) → :class:`ServerFilesUnsettledError` (the edge returns 409): neither
  resting target is well-defined.

Browsing (:class:`ListDir`) branches like read/edit: a running server lists its live
working set via the control plane's ListFiles, a server at rest reads Storage. History
(:class:`ListFileVersions`) and rollback (:class:`RollbackFile`) stay authoritative-only
regardless of run state: versions exist only on the authoritative copy, so history reads
Storage even while running, and rollback additionally requires the server at rest (it
republishes the authoritative copy, which would diverge from a live working set) and is
409 while running. The control plane carries no version or rollback command
(CONTROL_PLANE.md Section 5 table).

Edits are bounded to :data:`MAX_EDIT_BYTES`: file access rides the control plane for
small, interactive edits (ARCHITECTURE.md Section 7.2), so a larger write is refused
before any dispatch or Storage write. Reads are bounded to it too, on both branches: the
Worker refuses a larger file, and Storage refuses one at rest, and a retained version,
from its stored size before reading it. A larger file is downloaded instead.
"""

from __future__ import annotations

import asyncio
import errno
import gzip
import logging
import lzma
import os
import tarfile
import tempfile
import threading
import uuid
import zipfile
import zlib
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import IO, BinaryIO, Final, Literal, cast

from mc_server_dashboard_api.archive_member import (
    UPLOAD_HEADER_LIMITS,
    CapExceededError,
    CappedReader,
    EndCheckedReader,
    GzipMemberLimitError,
    GzipReader,
    HeaderCheckedTarInfo,
    HeaderLimitError,
)
from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.member_name import (
    MAX_DIRECTORY_DEPTH,
    MAX_MADE_DIRECTORY_PATH_BYTES,
    PATH_TOO_LONG,
    component_refusal,
    extent_refusal,
    member_name_refusal,
    path_size,
)
from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.command_dispatch import (
    dispatch_failure,
)
from mc_server_dashboard_api.servers.application.groups import (
    clear_marks_of_unmanaged_files,
)
from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.platform_properties import (
    read_assigned_resource_pack,
    refuse_platform_key_change,
)
from mc_server_dashboard_api.servers.application.spooled_upload import size_of
from mc_server_dashboard_api.servers.application.zip_entries import (
    directory_bytes,
    file_faults_kept_apart,
    has_a_costly_directory,
    open_member,
)
from mc_server_dashboard_api.servers.domain.author_directory import AuthorDirectory
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    ControlPlane,
    FileAccessReason,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    ArchiveTooLargeError,
    ContentDirProtectedError,
    FileAlreadyExistsError,
    FileOriginNotRecordedError,
    FileTooLargeError,
    InsufficientStorageError,
    InvalidFilePathError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotStoppedError,
    UnreadableArchiveError,
    UnsupportedPluginServerTypeError,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    FileEntry,
    FileEntryKind,
    FileSearchView,
    FileStore,
    FileVersion,
    VersionOrigin,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.plugin import content_dir_for_server_type
from mc_server_dashboard_api.servers.domain.server_properties import (
    ResourcePackProperties,
    properties_fit,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.upload_filename import (
    is_refused_filename_character,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerType,
    WorkerId,
)

_LOG = logging.getLogger(__name__)

# The edit-size cap. File access rides the control plane for small, interactive edits
# (server.properties, ops.json, a datapack file), not bulk world data, which moves on
# the data plane. 4 MiB covers config/text edits and bounds what a single edit puts on
# the latency-sensitive stream.
MAX_EDIT_BYTES = 4 * 1024 * 1024

# The one ``server.properties`` Mojang's server reads. A write to this path is checked
# against the platform-managed key set before it lands.
_PROPERTIES_REL_PATH = "server.properties"

# The Worker's generation marker (worker scratchformat.GenerationMarkerFile). The Worker
# stamps it at the working-set root on every hydrate and treats every root entry
# carrying this prefix as its own: a snapshot leaves them out and a hydrate does not
# unpack them. So the prefix is reserved at the root.
_GENERATION_MARKER_PREFIX = ".mcsd_generation"

# The object store's directory marker (object_store._DIR_MARKER): make-dir keeps a
# directory as a zero-byte ``<dir>/.dir`` object, which its listing hides and every
# later make-dir of that directory writes again. So the name is reserved at every level,
# on both backends.
_DIR_MARKER_NAME = ".dir"

# The upload-size cap. Unlike an interactive edit (which rides the control plane, hence
# the small MAX_EDIT_BYTES), an upload is an at-rest Storage-side operation, so it
# carries a much larger cap: whole mods/datapacks/world regions are plausible payloads.
# It bounds a single upload, and a single extracted archive's total.
MAX_UPLOAD_BYTES = 512 * 1024 * 1024

# The decompressed-size cap for an uploaded/restored backup archive, and for a server
# import's archive. The compressed body is bounded by its door's cap
# (MAX_BACKUP_UPLOAD_BYTES or MAX_IMPORT_UPLOAD_BYTES, each a little over 8 GiB), but
# compressed data can expand ~1000x, so the compressed cap alone does not bound how much
# a hostile archive inflates on extraction. 8 GiB bounds that amplification while
# covering a real Minecraft world. The bound counts ACTUAL decompressed bytes. At a
# backup's upload that is every one of them: headers, extended-header data and skipped
# member data as well as member data as it is drained. Restore counts the same toward
# its own 8 GiB, and the backup writers stay under it, so a backup the platform writes
# uploads again.
MAX_DECOMPRESSED_BYTES = 8 * 1024 * 1024 * 1024

# The archive-entry-count cap. The cumulative-size cap alone does not bound a
# member-count bomb: a tiny archive of hundreds of thousands of 1-byte members stays
# under MAX_UPLOAD_BYTES yet each member is a separate write (an atomic
# temp+fsync+rename, plus a retained version when it replaces a file), so an unbounded
# member count is a DoS amplification independent of total size. Directory members count
# too: they are not written, but each is a member the reader parses, a tar.gz header or
# a zip directory record. 10_000 entries covers a real mod/datapack/world archive while
# refusing a pathological count. Exceeding it is reported as
# :class:`ArchiveTooLargeError` (413), the response the extracted-size cap gives.
MAX_ARCHIVE_ENTRIES = 10_000

# How much to pull per chunk when streaming an archive member's decompressed bytes. The
# cumulative cap is enforced *during* decompression (every chunk is counted before the
# next is pulled), so a single high-ratio member cannot be fully materialized in memory
# before the guard trips.
_DECOMPRESS_CHUNK_BYTES = 1024 * 1024

# What each archive reader raises when an uploaded archive's own bytes do not read back.
# Both tar.gz readers decompress with ``GzipReader`` and walk the tar through
# ``EndCheckedReader``. A tar.gz fails in the gzip layer (``zlib.error``: not gzip,
# damaged deflate data, a header CRC that does not match or a reserved flag bit, a CRC32
# or ISIZE that does not match, bytes after a gzip member that are neither another
# member nor zero padding; ``EOFError`` for a cut; ``BadGzipFile`` for more than 10,000
# gzip members, ``GzipMemberLimitError``, which the doors catch first to name it) or in
# ``tarfile`` (``ReadError``: a bad first header, damaged deflate data under a header),
# and ``EndCheckedReader`` adds a ``ReadError`` for a walk that did not stop at the
# end-of-archive marker or anything but zeros past it, and for a walk that seeks back. A
# walk over the header limits is a ``ReadError`` too, ``HeaderLimitError``, which the
# doors catch first to name it. Both readers read the headers through
# ``HeaderCheckedTarInfo``, as restore does, so a header ``tarfile`` fails on with
# ``ValueError`` (a GNU sparse field that does not read as a number), ``IndexError`` (a
# tar cut inside an old GNU sparse extension block) or ``RecursionError`` (a chain of a
# few hundred extended headers), and one whose size, sparse map or name cannot describe
# a file as ``tarfile`` reads it, is a ``ReadError`` too. ``zipfile`` raises far more
# than ``BadZipFile``: ``zlib.error``, ``LZMAError`` and ``OSError`` (bzip2) for damaged
# member data, ``EOFError`` for short member data, ``RuntimeError`` for an encrypted
# member and (as its ``NotImplementedError`` subclass) for an unsupported compression
# method, ``ValueError`` (``UnicodeDecodeError`` among them) for a corrupt offset or
# name, and ``OverflowError`` for a zip64 offset past any seekable position (2**63 and
# up). Catching the builtins is safe only because no I/O fault can hide among them, and
# because the extraction's own refusals are ``ServerError`` s, never one of these. Every
# reader runs over the request's spool, and a fault reading it, or writing the spill an
# extract decompresses into, is kept apart from these
# (``zip_entries.file_faults_kept_apart``): it is the ``OSError`` it was, never an
# archive that does not read.
_TAR_GZ_READ_ERRORS: tuple[type[Exception], ...] = (
    tarfile.TarError,
    EOFError,
    zlib.error,
    gzip.BadGzipFile,
)
_ZIP_READ_ERRORS: tuple[type[Exception], ...] = (
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    OSError,
    EOFError,
    RuntimeError,
    ValueError,
    OverflowError,
)

# The default result cap for a file search. A search walks the whole authoritative
# subtree, so an unbounded match list could return a giant response. Exceeding it sets
# the ``truncated`` flag rather than erroring (a partial result is still useful).
MAX_SEARCH_RESULTS = 500

# The per-file size cap for a CONTENT search: a file larger than this is skipped (not
# grepped). Content search holds a whole file in memory and substring-scans it, so
# scanning a multi-GiB world region would be pointless (binary) and ruinous. 1 MiB
# covers configs / scripts / datapack JSON, the text files a content search is for.
MAX_SEARCH_FILE_BYTES = 1024 * 1024

# The aggregate scanned-files cap for a search. The per-file cap bounds a single read,
# but a content search over a working set of tens of thousands of files would still
# issue one read_file per under-cap file until the result cap is reached, a cost the
# small match count does not bound. 10_000 files covers a real working set's text config
# / datapack tree; exceeding it stops the walk and sets ``truncated``, as the result cap
# does.
MAX_SEARCH_SCANNED = 10_000

# How long a search may take. The scanned-files cap does not bound that: what a file
# costs depends on the store and on its load. Past it the search stops and sets
# ``truncated``, as at the other caps. It is half of the 125 s after which the
# Cloudflare tunnel gives up on a response (WEBUI_SPEC.md Section 6.3), so that the
# user gets what was found, also with the time that the checks before it take.
MAX_SEARCH_SECONDS = 60.0


def _refuse_root(rel_path: str) -> None:
    """Refuse a mutation OF the working-set root itself, however spelled.

    ``""``, ``.`` and ``./`` all name the root, so the path is judged as the store
    resolves it, not as the caller spelled it. Deleting the root is a wipe and
    moving it has nowhere to go, neither a file op (use backups/restore for
    whole-working-set lifecycle); it always exists, so it is never made.
    """

    if not PurePosixPath(rel_path).parts:
        raise InvalidFilePathError(rel_path)


def _guard_content_dir(server_type: ServerType, rel_path: str) -> None:
    """Reject a Files API path that is the content directory or a managed jar.

    The Plugin API alone manages the jars at the top level of the content directory
    (``mods/`` or ``plugins/``): a name ending in ``.jar`` or ``.jar.disabled``, in any
    case, as the restore reconcile counts them. A path below such a name, at any depth,
    is refused too: a real jar has no children, so the path could only make or touch a
    folder at a jar's name, which delete and rename refuse. Everything else under the
    content directory -- a plugin's config folder, a file nested in one, any other
    top-level file -- is user data and passes through. The judgment is by name alone, so
    a rename destination that does not exist yet is judged the same way as an existing
    path. Server types that do not support plugins (vanilla) are unguarded:
    :func:`content_dir_for_server_type` raises :class:`UnsupportedPluginServerTypeError`
    for those.
    """

    try:
        content_dir = content_dir_for_server_type(server_type)
    except UnsupportedPluginServerTypeError:
        return

    normalized = PurePosixPath(rel_path)
    if str(normalized) == content_dir:
        raise ContentDirProtectedError(rel_path)
    parts = normalized.parts
    if (
        len(parts) > 1
        and parts[0] == content_dir
        and parts[1].lower().endswith((".jar", ".jar.disabled"))
    ):
        raise ContentDirProtectedError(rel_path)


def _names_content_dir(server_type: ServerType, rel_path: str) -> bool:
    """True when *rel_path* is the content directory's own name.

    A delete or a rename source at that name is guarded only once the path is
    resolved, and only when a directory stands there: a regular file at the name
    holds no managed jar and is in the way of every one, so it is cleared like
    any other file. A name nothing stands at is the 404 the resolve answers.
    """

    try:
        content_dir = content_dir_for_server_type(server_type)
    except UnsupportedPluginServerTypeError:
        return False
    return str(PurePosixPath(rel_path)) == content_dir


def _is_root_server_properties(rel_path: str) -> bool:
    """True when *rel_path* is the root-level ``server.properties``.

    Only that one file is the one Mojang's server reads. A same-named file
    anywhere else in the tree (a backup copy, a template) is ordinary user data
    and is not guarded.
    """

    return str(PurePosixPath(rel_path)) == _PROPERTIES_REL_PATH


def _refuse_dir_at_root_properties(rel_path: str) -> None:
    """Refuse a mutation putting a DIRECTORY at the root properties path.

    ``rel_path`` is the path the operation materializes as a directory:
    :class:`MakeDir`'s target, or a directory rename's destination. The
    platform-managed-key guards cannot cover this case — a directory carries no
    keys and a baseline read of one raises — yet a directory standing there is
    exactly what the later platform-managed writes cannot survive: they publish a
    file at that path.

    Anything UNDER the name is refused too, because both doors create the destination's
    missing parents: ``server.properties/logs`` puts a directory at the guarded path
    just as directly as the name itself. A path is refused by name alone, before any
    Storage call — the answer depends on neither the file's presence nor its content.

    The **file-side** doors (a PUT, an upload, a file rename) reach the same directory
    by the same route, since each creates its destination's parents too. They pass the
    destination's PARENT, which is precisely the directory their write materializes:
    writing ``server.properties`` ITSELF is the legitimate case the key guards handle,
    and its parent is the root, which matches nothing here.

    The **whole-working-set** doors (a server import, a backup upload) publish an
    operator-supplied archive whose member names are already server-root-relative, or,
    an import's, are once the import maps each to the path it writes it at, so each
    member is its own joined target and is guarded the same way: a file member by its
    parent, a tar directory member by its own name. Both refuse before anything is
    committed or stored — the import before its server row exists, the upload before the
    archive reaches Storage, whose extraction is below the seam that could inspect it.
    """

    normalized = str(PurePosixPath(rel_path))
    if normalized == _PROPERTIES_REL_PATH or normalized.startswith(
        f"{_PROPERTIES_REL_PATH}/"
    ):
        raise InvalidFilePathError(rel_path, reason="platform_managed_path")


def _refuse_reserved_root_name(rel_path: str) -> None:
    """Refuse a mutation creating an entry at the Worker's marker name.

    ``rel_path`` is the full destination: the path a write, upload, rename, make-dir,
    import or backup member lands at. Its FIRST component is the root entry the mutation
    creates or writes into, whether the destination itself or a parent created on the
    way, so a root name carrying :data:`_GENERATION_MARKER_PREFIX` is refused whatever
    lies below it. An entry there is never the operator's: a snapshot leaves it out and
    a hydrate does not unpack it, so a file is lost once the server has run. A
    same-named entry deeper in the tree is ordinary user data. Reads, deletes and a
    rename AWAY are not mutations TO the name, so they stay open: they are how an
    operator clears an entry that stands there.
    """

    parts = PurePosixPath(rel_path).parts
    if parts and parts[0].startswith(_GENERATION_MARKER_PREFIX):
        raise InvalidFilePathError(rel_path, reason="reserved_name")


def _refuse_dir_marker_name(rel_path: str) -> None:
    """Refuse a files-API mutation naming an entry ``.dir``.

    ``rel_path`` is the full destination, as for :func:`_refuse_reserved_root_name`. On
    the object store a ``.dir`` file is hidden from every listing and emptied by the
    next make-dir of its directory, and a ``.dir`` directory stands beside the marker
    key of the same name, so any component named exactly ``.dir`` is refused, on both
    backends. Only the files-API doors ask: a backup holds the store's own markers as
    ``.dir`` members, so a backup upload and a restore cannot refuse the name, and an
    extract reads an empty one as the folder it marks (:func:`_marked_folder`). Reads,
    deletes and a rename AWAY stay open, so an entry that already has the name stays
    reachable.
    """

    if _DIR_MARKER_NAME in PurePosixPath(rel_path).parts:
        raise InvalidFilePathError(rel_path, reason="reserved_name")


def _refuse_unstorable(rel_path: str, *, is_dir: bool) -> None:
    """Refuse a name the member-name rule refuses.

    ``rel_path`` is a name the mutation creates, ``is_dir`` whether it is a
    directory. Too deep for the Worker to snapshot is ``path_too_deep``, a
    component past 255 bytes ``name_too_long`` and a path past 847 bytes
    ``path_too_long``, on either backend alike. A server import and the backup
    upload ask only this, so the platform's own export or backup of names a
    running server created still uploads again. So does a rollback that creates
    a deleted name again: the working set held that name before.
    """

    reason = member_name_refusal(rel_path, is_dir=is_dir)
    if reason is not None:
        raise InvalidFilePathError(rel_path, reason=reason)


def _refuse_unnamable(rel_path: str, *, is_dir: bool) -> None:
    """Refuse a name no files-API door may create.

    The member-name rule (:func:`_refuse_unstorable`), and on top of it the
    characters an uploaded file's name may not carry
    (:func:`~mc_server_dashboard_api.servers.domain.upload_filename.is_refused_filename_character`),
    in any component: ``invalid_name_character``. Call it on a path the traversal
    check has accepted, so a C0 or DEL character stays that check's
    ``invalid_path``. A name that already exists stays reachable: reads,
    deletes and a rename away do not ask.

    The lengths are judged before the characters, and each distinct character
    is looked at once, so the character scan is bounded: past the lengths, at
    most a path's worth of distinct characters is left, however long the string
    or however many ``.`` and ``/`` segments pad it. The lengths themselves cost
    a pass per segment, as the traversal check before them does. A lone
    surrogate is refused first, at the cost of one encode: no name may carry
    one, and the rule cannot measure one.
    """

    _refuse_lone_surrogate(rel_path)
    _refuse_unstorable(rel_path, is_dir=is_dir)
    _refuse_refused_characters(rel_path)


def _refuse_renamed(from_path: str, to_path: str, *, is_dir: bool) -> None:
    """Refuse a rename destination no files-API door may create.

    Judged as :func:`_refuse_unnamable` judges a created name, in the same order,
    with the one difference a move makes: a limit on where the name sits is
    judged only when the destination grows what it bounds, as for the names
    below a moved directory (:func:`_refuse_unstorable_subtree`). The depth is
    judged when the destination has more components than the source, a
    directory's destination counting as a level and a file's not; the path's
    length when it has more bytes. A move that grows neither makes no name
    deeper, or longer, than the source already is, so a name past a limit is
    renamed at its own level and length. Its components and its characters are
    new, so they are always judged.
    """

    _refuse_lone_surrogate(to_path)
    to_components, to_bytes = path_size(to_path)
    from_components, from_bytes = path_size(from_path)
    reason = component_refusal(to_path) or extent_refusal(
        directories=(to_components if is_dir else to_components - 1)
        if to_components > from_components
        else 0,
        path_bytes=to_bytes if to_bytes > from_bytes else 0,
    )
    if reason is not None:
        raise InvalidFilePathError(to_path, reason=reason)
    _refuse_refused_characters(to_path)


def _refuse_lone_surrogate(rel_path: str) -> None:
    try:
        rel_path.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidFilePathError(rel_path, reason="invalid_name_character") from None


def _refuse_refused_characters(rel_path: str) -> None:
    if any(is_refused_filename_character(c) for c in set(rel_path) - {"/"}):
        raise InvalidFilePathError(rel_path, reason="invalid_name_character")


async def _current_properties(
    file_store: FileStore, community_id: CommunityId, server_id: ServerId
) -> bytes:
    """The authoritative root ``server.properties`` bytes; absent -> ``b""``.

    The baseline every at-rest guard compares against. A wholly absent file is
    ``b""`` rather than an error: nothing is republished from the baseline, so an
    absent one simply makes every platform key in the incoming bytes an addition,
    which :func:`_refuse_platform_key_change` then refuses.
    """

    try:
        return await file_store.read_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=_PROPERTIES_REL_PATH,
        )
    except ServerFileNotFoundError:
        return b""


async def _refuse_platform_key_change(
    current: bytes,
    incoming: bytes,
    *,
    at_rest: bool,
    seeded: bool,
    resource_pack: ResourcePackProperties | None,
) -> None:
    """Raise when *incoming* changes a platform-managed key relative to *current*.

    The first offending key (sorted) names the refusal so the edge can say which
    one is off limits. *at_rest* says *current* is the Storage copy, where
    ``rcon.password`` is not compared, *seeded* that the server has an
    assigned port, so each of its starts writes its seed over the file first,
    and *resource_pack* the pack whose lines that seed begins with
    (:func:`refuse_platform_key_change`, :func:`_seeded_pack`).

    *incoming* past :data:`MAX_EDIT_BYTES` is :class:`FileTooLargeError` (413)
    instead of a comparison. The comparison is a full parse of the whole body, so
    letting an upload-sized (:data:`MAX_UPLOAD_BYTES`, 512 MiB) body reach it is
    minutes of CPU for one authenticated ``file:edit`` request. The cap costs
    nothing honest: a real ``server.properties`` is kilobytes, and the PUT already
    refuses a larger one for this very file. Capping every files-API door also
    keeps the BASELINE bounded in practice: no oversized copy can be planted
    through this API for a later guard to choke on reading back.

    Only *incoming* is capped. An oversized *current*, which a running server can write,
    is compared rather than refused, because refusing it would leave exactly that
    pathological file undeletable. That uncapped side is why the comparison runs on a
    worker thread rather than on the event loop: seconds of parsing for one such file
    would stall every other request for as long.

    Every route that can reach this must map :class:`FileTooLargeError` to 413.
    The PUT, upload, rename and rollback routes all do. The removal guards
    (delete, and a rename's ``from`` side) pass ``incoming=b""``, so they can
    never trip the cap and need no mapping of their own.
    """

    if len(incoming) > MAX_EDIT_BYTES:
        raise FileTooLargeError(str(len(incoming)))
    await refuse_platform_key_change(
        current,
        incoming,
        at_rest=at_rest,
        seeded=seeded,
        # A files-API write changes no assignment.
        current_pack=resource_pack,
        incoming_pack=resource_pack,
    )


async def _seeded_pack(
    uow: UnitOfWork, server_id: ServerId, rel_path: str, public_base_url: str
) -> ResourcePackProperties | None:
    """The assigned pack, whose lines the server's next start seeds first, for a
    write to the root ``server.properties``; ``None``, unread, for any other path.

    Read in *uow*, which the caller has entered, with the ``public_base_url`` a
    start renders the pack's address with, so the guard models those lines byte
    for byte.
    """

    if not _is_root_server_properties(rel_path):
        return None
    return await read_assigned_resource_pack(
        uow, server_id=server_id, public_base_url=public_base_url
    )


async def _guard_at_rest_properties(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
    incoming: bytes,
    seeded: bool,
    resource_pack: ResourcePackProperties | None,
) -> None:
    """Refuse an at-rest write that changes a platform-managed key.

    The one guard every at-rest door to the root ``server.properties`` runs: the PUT's
    at-rest branch, a delete or rename-away (``incoming=b""``: removing the file removes
    its keys), a rename onto the name, and an upload. An extract and a rollback make the
    same comparison themselves (:func:`_refuse_platform_key_change`). Whatever the
    operation, the question is the same — do the bytes this operation leaves in the file
    change a key the platform owns? — so the baseline is always the authoritative
    Storage copy these paths all land on.

    A path that is not the root file returns before any Storage read, so an
    ordinary delete/rename/upload costs no extra I/O. Oversized *incoming* bytes
    are 413 rather than compared (see :func:`_refuse_platform_key_change`, which
    *seeded* and *resource_pack* are passed to).
    """

    if not _is_root_server_properties(rel_path):
        return
    await _refuse_platform_key_change(
        await _current_properties(file_store, community_id, server_id),
        incoming,
        at_rest=True,
        seeded=seeded,
        resource_pack=resource_pack,
    )


async def _refuse_properties_past_start(
    content: bytes, *, game_port: int | None
) -> None:
    """Refuse *content* as the root ``server.properties`` of a server on *game_port*
    when the server could not start on it.

    The Worker reads at most 4 MiB of the file at start, once it has written its seed
    over it for a server with a port (:func:`properties_fit`). That grows a file that
    already holds the seed's lines by a second copy of them, 109 bytes with a five-digit
    port, by the difference where its password is shorter than the seed's 43 characters,
    and by up to 3 bytes that close its last line. A file that would not fit is
    :class:`FileTooLargeError`, as one past :data:`MAX_EDIT_BYTES` is. Every files-API
    door that lands bytes on that file asks this before it writes. That cap is judged
    first, so an uncapped read, a rename's source or a rollback's version, is refused
    before it is parsed.
    """

    if len(content) > MAX_EDIT_BYTES:
        raise FileTooLargeError(str(len(content)))
    # The measure parses the whole file: seconds at 4 MiB of short lines.
    if not await asyncio.to_thread(properties_fit, content, game_port=game_port):
        raise FileTooLargeError(str(len(content)))


def _is_running(server: Server) -> bool:
    return (
        server.desired_state is DesiredState.RUNNING
        and server.observed_state is ObservedState.RUNNING
        and server.assigned_worker_id is not None
    )


# The 422 problem reason each non-default file-access reason maps to. UNSPECIFIED (a
# genuine path denial) is ``invalid_path``; PAYLOAD_TOO_LARGE is handled separately as a
# 413, so it is not in this table.
_INVALID_PATH_REASON: dict[FileAccessReason, str] = {
    FileAccessReason.IS_A_DIRECTORY: "is_a_directory",
    FileAccessReason.NOT_A_DIRECTORY: "not_a_directory",
    FileAccessReason.SYMLINK_REFUSED: "symlink_refused",
}


def _map_file_status(server_id: ServerId, kind: str, outcome: CommandOutcome) -> None:
    """Translate a Worker file-command failure to a servers file error.

    ``kind`` is the command label (the calling use case) so an unmapped failure is
    logged once with server and kind context before raising.

    A ``FILE_ACCESS_DENIED`` outcome is refined by ``file_access_reason``: the Worker
    emits that umbrella status for several conditions that are NOT path-syntax problems,
    so each is mapped to an honest error instead of a blanket ``invalid_path``.
    ``PAYLOAD_TOO_LARGE`` raises :class:`FileTooLargeError` (413); ``IS_A_DIRECTORY`` /
    ``NOT_A_DIRECTORY`` / ``SYMLINK_REFUSED`` raise :class:`InvalidFilePathError`
    carrying the matching 422 problem reason; ``UNSPECIFIED`` (a genuine path denial, or
    an older Worker that never set the field) is 422 ``invalid_path``.
    """

    if outcome.status is CommandStatus.SERVER_NOT_FOUND:
        # The Worker reports a missing target file (or no such running server);
        # either way the path the caller asked for is not there.
        raise ServerFileNotFoundError(str(server_id.value))
    if outcome.status is CommandStatus.FILE_ACCESS_DENIED:
        if outcome.file_access_reason is FileAccessReason.PAYLOAD_TOO_LARGE:
            raise FileTooLargeError(outcome.message or str(server_id.value))
        reason = _INVALID_PATH_REASON.get(outcome.file_access_reason, "invalid_path")
        raise InvalidFilePathError(
            outcome.message or str(server_id.value), reason=reason
        )
    raise dispatch_failure(server_id=server_id, kind=kind, outcome=outcome)


@dataclass(frozen=True)
class ReadFile:
    """Read a file, branching at-rest -> Storage / running -> Worker (file:read).

    Either way a file past :data:`MAX_EDIT_BYTES` is :class:`FileTooLargeError`.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    file_store: FileStore

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> bytes:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)

        if server.is_at_rest():
            return await self.file_store.read_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                max_bytes=MAX_EDIT_BYTES,
            )
        if _is_running(server):
            self.file_store.validate_rel_path(rel_path)
            outcome = await self.control_plane.read_file(
                worker_id=server.assigned_worker_id,  # type: ignore[arg-type]
                server_id=server_id,
                rel_path=rel_path,
            )
            if not outcome.success:
                _map_file_status(server_id, "ReadFile", outcome)
            return outcome.file_content
        raise ServerFilesUnsettledError(str(server_id.value))


@dataclass(frozen=True)
class DirListing:
    """A directory listing returned by :class:`ListDir`.

    ``truncated`` is set only on the running path when the Worker clipped the
    listing to its per-listing cap; the at-rest Storage path is never truncated.
    """

    entries: list[FileEntry]
    truncated: bool = False


def _is_dir_marker(name: str, kind: FileEntryKind) -> bool:
    """Whether a listed entry is a ``.dir`` file, which :class:`ListDir` leaves out.

    It is the object store's folder marker, which that store's own listing hides
    and the hydrate carries to the Worker as a file. On fs it is a file that a
    restored object-store backup, an import or the server's own code left. The
    name is reserved on both backends, so ``ListDir`` leaves it out on both, at
    rest and running. A directory named ``.dir`` is listed.
    """

    return name == _DIR_MARKER_NAME and kind is FileEntryKind.FILE


def _is_platform_marker(dir_path: str, name: str, kind: FileEntryKind) -> bool:
    """Whether a running listing's entry is a marker of the platform's own.

    ``dir_path`` is the listed directory as the store resolves it. A root entry
    named with :data:`_GENERATION_MARKER_PREFIX` is the Worker's, which a
    snapshot leaves out. A ``.dir`` file is :func:`_is_dir_marker`.
    """

    if dir_path == "." and name.startswith(_GENERATION_MARKER_PREFIX):
        return True
    return _is_dir_marker(name, kind)


@dataclass(frozen=True)
class ListDir:
    """Browse a directory, branching at-rest -> Storage / running -> Worker (file:read).

    For a running server the listing comes from the Worker's live working set via
    ListFiles over the control plane; for a server at rest it reads the authoritative
    Storage copy. Both sources yield the same :class:`FileEntry` shape (name / kind /
    size). Neither lists a ``.dir`` file (:func:`_is_dir_marker`), and the running
    listing also leaves out the Worker's generation markers at the root, which no
    snapshot carries to the store (:func:`_is_platform_marker`). So both list the same
    names, except a root entry with that prefix that a store holds, which lists at rest
    only, and what the running server has changed since the store's copy was published.
    A disconnected worker surfaces :class:`WorkerUnavailableError` (the edge returns
    503), matching read/edit.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    file_store: FileStore

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> DirListing:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)

        if server.is_at_rest():
            entries = await self.file_store.list_dir(
                community_id=community_id, server_id=server_id, rel_path=rel_path
            )
            return DirListing(
                entries=[e for e in entries if not _is_dir_marker(e.name, e.kind)],
                truncated=False,
            )
        if _is_running(server):
            # The Worker lists the root only as "." or "", so send the path the store
            # resolves rather than the caller's spelling.
            resolved = self.file_store.validate_rel_path(rel_path)
            outcome = await self.control_plane.list_files(
                worker_id=server.assigned_worker_id,  # type: ignore[arg-type]
                server_id=server_id,
                rel_path=resolved,
            )
            if not outcome.success:
                _map_file_status(server_id, "ListDir", outcome)
            listing = outcome.listing
            cp_entries = () if listing is None else listing.entries
            return DirListing(
                entries=[
                    FileEntry(name=e.name, kind=e.kind, size=e.size)
                    for e in cp_entries
                    if not _is_platform_marker(resolved, e.name, e.kind)
                ],
                truncated=False if listing is None else listing.truncated,
            )
        raise ServerFilesUnsettledError(str(server_id.value))


@dataclass(frozen=True)
class WriteFile:
    """Edit a file, branching at-rest -> Storage / running -> Worker (file:edit).

    The target may not be a path UNDER the root ``server.properties`` name (422
    ``platform_managed_path``): the write creates its parents, so such a path stands a
    directory where the platform publishes a file.

    The root ``server.properties`` of a server with a port must still be at most 4 MiB,
    the most the Worker reads at start, once the next start has written its seed over
    it, before and after the file's other lines with a 43-character password
    (:func:`properties_fit`). A file that would not be is :class:`FileTooLargeError`, as
    one past 4 MiB is, before either branch.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # The deployment's public base URL, which a start renders the assigned pack's
    # ``resource-pack`` line with: the platform-key guard models that line.
    public_base_url: str = ""

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        if len(content) > MAX_EDIT_BYTES:
            raise FileTooLargeError(str(len(content)))
        # The version this write captures records who changed the file away from it;
        # ``None`` records the operation with no user.
        origin = VersionOrigin(actor_id=actor_id, operation=ops.FILE_WRITE)
        # The write creates the target's missing parents, so a path UNDER the root
        # server.properties name leaves a DIRECTORY at the name.
        _refuse_dir_at_root_properties(str(PurePosixPath(rel_path).parent))
        # Before the running/at-rest branch: a running write would overwrite the
        # Worker's own marker in the live working set.
        _refuse_reserved_root_name(rel_path)
        _refuse_dir_marker_name(rel_path)
        # The name rule, before the branch too: a running write creates the name in the
        # live working set, which the stop-time snapshot publishes. It judges a path the
        # traversal check accepted.
        self.file_store.validate_rel_path(rel_path)
        _refuse_unnamable(rel_path, is_dir=False)

        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the at-rest check and the Storage
        # write: a start that flips desired=running must serialize with an at-rest edit,
        # not race the authoritative write. The running branch takes it too.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                pack = await _seeded_pack(
                    self.uow, server_id, rel_path, self.public_base_url
                )

            _guard_content_dir(server.server_type, rel_path)
            if _is_root_server_properties(rel_path):
                await _refuse_properties_past_start(content, game_port=server.game_port)

            if server.is_quiescent():
                await self._guard_platform_managed_keys(
                    community_id=community_id,
                    server_id=server_id,
                    worker_id=None,
                    rel_path=rel_path,
                    content=content,
                    seeded=server.game_port is not None,
                    resource_pack=pack,
                )
                # The at-rest write relies on the lifecycle lock.
                await lock.ensure_held()
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=rel_path,
                    content=content,
                    origin=origin,
                )
                await clear_marks_of_unmanaged_files(self.uow, server_id, [rel_path])
                return
            if _is_running(server):
                await self._guard_platform_managed_keys(
                    community_id=community_id,
                    server_id=server_id,
                    worker_id=server.assigned_worker_id,
                    rel_path=rel_path,
                    content=content,
                    seeded=server.game_port is not None,
                    resource_pack=pack,
                )
                # Version the authoritative copy before the worker overwrites the live
                # working set, so a running edit is as recoverable as an at-rest one
                # (FR-FILE-3). The worker's EditFile mutates only the live set and a
                # later snapshot then publishes it as the new authoritative copy, so the
                # prior content must be snapshotted HERE or it is lost.
                captured = await self._snapshot_authoritative(
                    community_id, server_id, rel_path
                )
                outcome = await self.control_plane.edit_file(
                    worker_id=server.assigned_worker_id,  # type: ignore[arg-type]
                    server_id=server_id,
                    rel_path=rel_path,
                    content=content,
                )
                if not outcome.success:
                    _map_file_status(server_id, "WriteFile", outcome)
                # The user goes on the version only now the Worker has accepted the
                # edit: a refused or failed one names no user, and the next edit's
                # retain skips this version, recording none.
                if captured is not None:
                    try:
                        await self.file_store.record_origin(
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=rel_path,
                            version_id=captured,
                            origin=origin,
                        )
                    except ServerFileStorageUnavailableError as exc:
                        # The edit has landed; only its user was not recorded.
                        raise FileOriginNotRecordedError(str(server_id.value)) from exc
                return
            # A crashed server (desired=RUNNING, observed=CRASHED) lands here -> 409,
            # not an at-rest Storage edit: a later stop dispatches a final snapshot of
            # the crashed working set, which would CLOBBER any authoritative edit made
            # while crashed. Requiring stop-first puts that final snapshot before any
            # at-rest edit. A server at rest that the stop still holds for that final
            # snapshot lands here too, as ``server_assigned``.
            raise server.not_quiescent_error(ServerFilesUnsettledError)

    async def _guard_platform_managed_keys(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId | None,
        rel_path: str,
        content: bytes,
        seeded: bool,
        resource_pack: ResourcePackProperties | None,
    ) -> None:
        """Refuse a ``server.properties`` write that changes a platform key.

        The configuration path already keeps these keys out of user input; without
        this the files API is the same file's undefended second door — a hand edit
        through the file browser could move ``server-port`` behind the DB's back or
        set ``rcon.password`` to a value the worker does not hold. The incoming
        text is compared against the file's own current bytes, so a write that
        leaves the platform keys exactly as they are goes through and only the
        user's own keys are editable.

        Both doors are covered: a running edit lands in the live working set that
        the stop-time snapshot publishes as the next authoritative copy, which
        reaches the same file by a slower route.

        The baseline is always the copy this write actually lands on -- Storage at
        rest, the worker's live set while running -- because that is also the copy
        the editor read the text back from. The two legitimately disagree in these
        very keys: Minecraft's boot rewrite fills in defaults the seeded file
        omits (the resource-pack keys among them) and escapes ``:`` in values, and
        Storage's ``current/`` stays frozen until the next snapshot. Comparing a
        running edit against Storage would therefore refuse an honest motd edit,
        naming a key the user never touched.

        A server in neither state never reaches here: the caller raises
        :class:`ServerFilesUnsettledError` (409) without a baseline read.
        """

        if worker_id is None:
            # The at-rest baseline is the authoritative Storage copy, which is what
            # every other at-rest write path guards against too.
            await _guard_at_rest_properties(
                self.file_store,
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                incoming=content,
                seeded=seeded,
                resource_pack=resource_pack,
            )
            return
        if not _is_root_server_properties(rel_path):
            return
        try:
            outcome = await self.control_plane.read_file(
                worker_id=worker_id,
                server_id=server_id,
                rel_path=_PROPERTIES_REL_PATH,
            )
            if not outcome.success:
                _map_file_status(server_id, "WriteFile", outcome)
            current = outcome.file_content
        except ServerFileNotFoundError:
            # No copy to compare against. Nothing is republished from this: it only
            # makes every platform key in the incoming text an addition, which is
            # refused below.
            current = b""
        await _refuse_platform_key_change(
            current,
            content,
            at_rest=False,
            seeded=seeded,
            resource_pack=resource_pack,
        )

    async def _snapshot_authoritative(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
    ) -> str | None:
        """Retain the current authoritative bytes of ``rel_path`` as a version.

        Retains the file's current bytes via the seam's retain-only-if-changed primitive
        (FR-FILE-3): it captures a version the same way the at-rest edit's
        retain-before-overwrite does, while leaving the authoritative ``current/``
        content identical.

        - The authoritative copy may be STALE relative to the live working set (a worker
          holds the live set; Storage's ``current/`` is frozen until the next snapshot).
          Only what Storage holds can be retained.
        - A file created while running has no authoritative copy yet: there is
          nothing to retain, so the edit proceeds unversioned rather than failing
          (the seam treats a missing copy as a no-op).
        - Repeated running edits to the same path snapshot the same frozen authoritative
          bytes each time, but the seam dedups them against the newest retained version,
          so identical snapshots do not churn the bounded version ring and evict
          distinct at-rest versions.

        Returns the captured version's id, ``None`` when nothing was captured. The
        capture records no origin; the caller records one once the edit is accepted, and
        a skipped capture gets none, so an older version keeps the one it has.
        """

        return await self.file_store.retain_if_changed(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
        )


# The operations the Files use cases record with a version they capture. An origin
# naming any other code is not one this API wrote, so it lists as not recorded, and no
# other text a store holds reaches the history.
_RECORDED_OPERATIONS: Final = frozenset(
    {ops.FILE_WRITE, ops.FILE_UPLOAD, ops.FILE_DELETE, ops.FILE_ROLLBACK}
)


@dataclass(frozen=True)
class ListedFileVersion:
    """A retained version with its recorded user's username resolved.

    ``version.origin`` is the change that replaced the version's content, or
    ``None`` when none is recorded. ``changed_by_username`` is ``None`` when no
    user is recorded or the user no longer exists; the client then shows the id.
    """

    version: FileVersion
    changed_by_username: str | None


@dataclass(frozen=True)
class ListFileVersions:
    """List retained prior versions of a file (file:history, FR-FILE-3).

    History lives only on the authoritative copy; a running server still answers from
    Storage. An at-rest edit, upload, delete or rollback retains the content it
    replaces, and a running edit snapshots the authoritative copy before dispatching to
    the worker, so both branches populate history.

    Each version comes with who changed the file away from it, and how, when that was
    recorded. The users are resolved to usernames at read time, in one batch lookup
    through the :class:`AuthorDirectory`.
    """

    uow: UnitOfWork
    file_store: FileStore
    users: AuthorDirectory

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> list[ListedFileVersion]:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        versions = [
            version
            if version.origin is None
            or version.origin.operation in _RECORDED_OPERATIONS
            else replace(version, origin=None)
            for version in await self.file_store.list_versions(
                community_id=community_id, server_id=server_id, rel_path=rel_path
            )
        ]
        actors = {
            version.origin.actor_id
            for version in versions
            if version.origin is not None and version.origin.actor_id is not None
        }
        usernames = await self.users.usernames_for(list(actors))
        return [
            ListedFileVersion(
                version=version,
                changed_by_username=None
                if version.origin is None or version.origin.actor_id is None
                else usernames.get(version.origin.actor_id),
            )
            for version in versions
        ]


@dataclass(frozen=True)
class ReadFileVersion:
    """Read a specific retained version's bytes (file:read, FR-FILE-3).

    The history drawer's preview-before-rollback read. Like :class:`ListFileVersions`,
    versions live only on the authoritative copy, so this has no running/at-rest branch:
    it loads the server (to 404 on a missing one) and reads the version directly from
    Storage regardless of run state. A version past :data:`MAX_EDIT_BYTES` is
    :class:`FileTooLargeError`, as a file read is.
    """

    uow: UnitOfWork
    file_store: FileStore

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
    ) -> bytes:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        return await self.file_store.read_version(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            version_id=version_id,
            max_bytes=MAX_EDIT_BYTES,
        )


@dataclass(frozen=True)
class RollbackFile:
    """Roll a file back to a retained version (file:rollback, FR-FILE-3).

    Rollback republishes the authoritative copy, so it requires the server at rest, as a
    restore does (REQUIREMENTS.md Section 6.9: a hot replacement of a live working set
    is unsafe). Running -> :class:`ServerNotStoppedError` (409).

    A rollback of a file that no longer exists creates its name again, so it asks the
    member-name rule first (:func:`_refuse_unstorable`). A name still there is
    republished in place, so it does not ask.

    A managed jar is the Plugin API's alone (:func:`_guard_content_dir`), as for every
    other Files mutation.
    """

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # The deployment's public base URL, which a start renders the assigned pack's
    # ``resource-pack`` line with: the platform-key guard models that line.
    public_base_url: str = ""

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        version_id: str,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        # A version retained of a reserved root entry must not be republished, nor a
        # child path recreate the directory.
        _refuse_reserved_root_name(rel_path)
        _refuse_dir_marker_name(rel_path)
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the at-rest check and the republish
        # so a concurrent start cannot race the rollback.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                pack = await _seeded_pack(
                    self.uow, server_id, rel_path, self.public_base_url
                )
            if not server.is_quiescent():
                raise server.not_quiescent_error(ServerNotStoppedError)
            _guard_content_dir(server.server_type, rel_path)
            if not await _path_exists(
                self.file_store, community_id, server_id, rel_path
            ):
                # The rollback creates the name again.
                _refuse_unstorable(rel_path, is_dir=False)
            if _is_root_server_properties(rel_path):
                # Republishing a retained version is a write of those bytes, so a
                # version predating a re-port would reinstate the stale value behind the
                # DB's back. An older rcon.password is not refused: the comparison
                # leaves it out at rest. The version is read first, so an unknown
                # version stays the 404 the rollback itself would have raised.
                version_content = await self.file_store.read_version(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=rel_path,
                    version_id=version_id,
                )
                # The server must still be able to start on it.
                await _refuse_properties_past_start(
                    version_content, game_port=server.game_port
                )
                await _refuse_platform_key_change(
                    await _current_properties(self.file_store, community_id, server_id),
                    version_content,
                    at_rest=True,
                    seeded=server.game_port is not None,
                    resource_pack=pack,
                )
            # The republish relies on the lifecycle lock.
            await lock.ensure_held()
            await self.file_store.rollback(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                version_id=version_id,
                origin=VersionOrigin(actor_id=actor_id, operation=ops.FILE_ROLLBACK),
            )
            await clear_marks_of_unmanaged_files(self.uow, server_id, [rel_path])


def _join(dir_path: str, name: str) -> str:
    """Join an upload target dir with a file/entry name into a rel_path."""

    base = "" if dir_path in ("", ".") else dir_path.rstrip("/")
    return f"{base}/{name}" if base else name


def _archive_entries(
    filename: str,
    content: BinaryIO,
    *,
    max_bytes: int,
    max_entries: int,
    out: IO[bytes] | None = None,
) -> Iterator[tuple[str, int]]:
    """Yield ``(entry_path, size)`` for a zip / tar.gz upload, validated per entry.

    Each member's bytes are written to ``out`` as they decompress, one member after
    another, when ``out`` is given, and dropped otherwise: no member is held whole.
    ``content`` is read from its start.

    Per-entry defences (FR-FILE-4, the zip-slip class): every member path must be
    relative with no ``..`` component (a hostile entry like ``../../etc/passwd`` is the
    zip-slip vector), and only regular files are accepted — a symlink, device, or other
    special member is refused outright rather than materialized. Directory members carry
    no bytes and are not written (their files re-create them); they count toward the
    entry cap all the same. Raises :class:`InvalidFilePathError` for an unsafe or
    special member, and :class:`UnreadableArchiveError` when the reader itself fails on
    the archive's bytes (truncated, not an archive, damaged, encrypted).

    The cumulative extracted size is capped at ``max_bytes`` and the member count at
    ``max_entries`` (both decompression-bomb guards); raises
    :class:`ArchiveTooLargeError` when either running total would exceed its cap. The
    size cap is enforced *during* decompression on both paths (a member is read in
    chunks, counted as it inflates), so a single high-ratio member cannot be
    materialized in memory before the guard trips. A tar.gz is read through
    :class:`~mc_server_dashboard_api.archive_member.CappedReader` too, so every byte it
    decompresses counts toward ``max_bytes``, headers and skipped data included. A walk
    that seeks back, or reads a chain of extended headers too long for ``tarfile``, is
    :class:`UnreadableArchiveError`. So is a member header the storage walks refuse,
    read through ``HeaderCheckedTarInfo`` as they read it. So is one over the header
    limits, named in its ``refusal``: more than 1 MiB of headers between two members, or
    members holding more than 32 PAX records each or 8 Mi characters of names, link
    names and PAX records in all, or more than 1,000,000 GNU sparse regions in all. A
    gzip stream of more than 10,000 members is named there too.

    The validate pass (:func:`_validate_archive`) and the write pass both run over this
    generator, so the per-entry checks are defined once. The validate pass drains it;
    the write pass reads it again into an :class:`ArchiveSpill`, from which each member
    is written. A fault reading ``content`` or writing ``out`` is the ``OSError`` it was
    (the comment on ``_TAR_GZ_READ_ERRORS``).
    """

    if filename.endswith(".zip"):
        entries, read_errors = _zip_entries, _ZIP_READ_ERRORS
    elif filename.endswith((".tar.gz", ".tgz")):
        entries, read_errors = _tar_gz_entries, _TAR_GZ_READ_ERRORS
    else:
        raise InvalidFilePathError(filename)
    with (
        file_faults_kept_apart(content) as archive,
        nullcontext(None) if out is None else file_faults_kept_apart(out) as sink,
    ):
        try:
            yield from entries(
                archive, max_bytes=max_bytes, max_entries=max_entries, out=sink
            )
        except (HeaderLimitError, GzipMemberLimitError) as exc:
            raise UnreadableArchiveError(filename, refusal=str(exc)) from exc
        except read_errors as exc:
            raise UnreadableArchiveError(filename) from exc
        except CapExceededError as exc:
            raise ArchiveTooLargeError(str(exc)) from exc


def _validate_archive(
    filename: str, content: BinaryIO, *, max_bytes: int, max_entries: int
) -> None:
    """Dry-run the hardened extraction so a rejection happens before any write.

    Iterates the entire archive through the SAME :func:`_archive_entries` checks
    (traversal / symlink / special-member, cumulative size, entry count) and drops its
    bytes — nothing is persisted. If the whole archive validates this returns; otherwise
    it raises the same :class:`InvalidFilePathError` / :class:`ArchiveTooLargeError` /
    :class:`UnreadableArchiveError` the write pass would. Running this first means a
    mid-archive rejection (zip-slip / size cap / entry-count / an archive that stops
    reading) leaves NOTHING written.
    """

    for _entry_path, _size in _archive_entries(
        filename, content, max_bytes=max_bytes, max_entries=max_entries
    ):
        pass


# The errnos of a full disk and of a full quota.
_FULL_DISK_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT})


@contextmanager
def refuse_full_temp_dir(request: str, step: str) -> Iterator[None]:
    """Answer a full temporary directory in the block: the errnos of a full disk or
    quota are :class:`InsufficientStorageError`, with a ``WARNING`` naming the errno
    and the directory.

    The block must write to the temporary directory alone: a full store is not
    answered so.
    """

    try:
        yield
    except OSError as exc:
        if exc.errno not in _FULL_DISK_ERRNOS:
            raise
        _LOG.warning(
            "%s refused: %s %s into %s",
            request,
            errno.errorcode[exc.errno],
            step,
            tempfile.gettempdir(),
        )
        raise InsufficientStorageError(str(exc)) from exc


@dataclass(frozen=True)
class SpilledMember:
    """An archive member in an :class:`ArchiveSpill`: its path, and where its
    bytes lie in the spill."""

    path: str
    offset: int
    size: int


@dataclass
class ArchiveSpill:
    """An archive's members, decompressed one after another into one temporary file.

    The extract and the import read an archive on the archive-validation pool, the whole
    of it before the first write, and write each member from elsewhere: the fs backend
    under the server's lock, the object backend a part at a time. So the read
    decompresses every member into this file (:meth:`fill`), and each write is handed a
    view of its member's bytes there (:meth:`open`), which it reads without
    decompressing anything. One file holds all the members, so an archive of thousands
    of them takes one descriptor. It lies in the API's temporary directory, and is gone
    once the spill is closed.

    A write reads its view on a thread of its own, which runs on past a
    cancelled request, and so past the close. By then the spill's descriptor
    may name another file, another request's spool say, so the close and each
    read of a view take one lock, and a view of a closed spill reads nothing.
    """

    members: list[SpilledMember] = field(default_factory=list)
    _file: IO[bytes] = field(default_factory=lambda: tempfile.TemporaryFile())
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __enter__(self) -> ArchiveSpill:
        return self

    def __exit__(self, *exc_info: object) -> None:
        with self._lock:
            try:
                self._file.close()
            except OSError:
                # The close flushes what is still buffered, and on a full disk fails as
                # the spill did. The file is closed all the same, and its bytes are
                # dropped with it, so the error that ended the block stands.
                if exc_info[1] is None:
                    raise

    def fill(
        self, filename: str, content: BinaryIO, *, max_bytes: int, max_entries: int
    ) -> None:
        """Decompress the members of ``content`` into the spill, in archive order."""

        offset = 0
        for path, size in _archive_entries(
            filename,
            content,
            max_bytes=max_bytes,
            max_entries=max_entries,
            out=self._file,
        ):
            self.members.append(SpilledMember(path, offset, size))
            offset += size
        self._file.flush()

    def add(self, path: str, data: bytes) -> SpilledMember:
        """Append ``data`` to the spill, after the archive's members, as a file to write
        at ``path`` (a modpack's download).

        The member is returned, not listed in :attr:`members`, which stay the
        archive's.
        """

        with self._lock:
            offset = self._file.seek(0, os.SEEK_END)
            self._file.write(data)
            self._file.flush()
        return SpilledMember(path, offset, len(data))

    def open(self, member: SpilledMember) -> BinaryIO:
        """``member``'s bytes as a file, read from its start to its end."""

        return cast(BinaryIO, _SpilledBytes(self, member))

    def read(self, member: SpilledMember, limit: int | None = None) -> bytes:
        """``member``'s bytes, or the first ``limit`` of them."""

        return _SpilledBytes(self, member).read(-1 if limit is None else limit)

    def read_at(self, offset: int, size: int) -> bytes:
        """Up to ``size`` bytes of the spill from ``offset``.

        ``os.pread`` leaves the spill's own position alone, so the read of one
        member never moves another's. A closed spill is ``ValueError``, as a
        closed file is.
        """

        with self._lock:
            if self._file.closed:
                raise ValueError("read of a closed archive spill")
            return os.pread(self._file.fileno(), size, offset)


class _SpilledBytes:
    """A spilled member's bytes, read from the spill at their offset."""

    def __init__(self, spill: ArchiveSpill, member: SpilledMember) -> None:
        self._spill = spill
        self._member = member
        self._read = 0

    def seek(self, offset: int) -> int:
        self._read = offset
        return offset

    def read(self, size: int = -1) -> bytes:
        left = self._member.size - self._read
        wanted = left if size < 0 else min(size, left)
        chunks: list[bytes] = []
        while wanted > 0:
            chunk = self._spill.read_at(self._member.offset + self._read, wanted)
            if not chunk:
                break
            chunks.append(chunk)
            self._read += len(chunk)
            wanted -= len(chunk)
        return b"".join(chunks)


def _marked_folder(target: str, size: int) -> str | None:
    """The folder an extracted member stands for, or ``None`` for a file.

    A backup of the object store holds a folder make-dir created as its marker,
    an empty ``<folder>/.dir`` member. An extract reads such a member as that
    folder, as a restore does, and makes the folder rather than write the
    member. A ``.dir`` member with content is no marker: it is a file the
    reserved name refuses.
    """

    path = PurePosixPath(target)
    if size == 0 and path.name == _DIR_MARKER_NAME:
        return str(path.parent)
    return None


def _judge_extract_target(
    file_store: FileStore, server_type: ServerType, target: str, size: int
) -> None:
    """Refuse an archive member by the path it extracts to, before any write.

    ``target`` is the member joined to the upload's directory, ``size`` its length. A
    member named ``server.properties/x`` (or any member under a directory of that name)
    extracts through the same parent-creating write, leaving a DIRECTORY at the guarded
    path; the same member under a subdirectory is ordinary user data. The name rule runs
    after the traversal check the write would make, so a member that fails either
    refuses the archive before anything is written. A folder marker
    (:func:`_marked_folder`) is judged as a make-dir of its folder is. Pure, so the
    extract runs it on the archive pool.
    """

    folder = _marked_folder(target, size)
    if folder is not None:
        _judge_made_dir(file_store, folder)
        _guard_content_dir(server_type, folder)
        return
    _guard_content_dir(server_type, target)
    _refuse_dir_at_root_properties(str(PurePosixPath(target).parent))
    _refuse_reserved_root_name(target)
    _refuse_dir_marker_name(target)
    file_store.validate_rel_path(target)
    _refuse_unnamable(target, is_dir=False)


# The paths an extract writes, as nested directories: a name maps to what the members
# write below it, or to ``None`` for a file.
type _TargetTree = dict[str, _TargetTree | None]


def _target_tree(targets: Iterable[str]) -> _TargetTree:
    """The tree the members at ``targets`` write, refusing one that clashes with a
    member before it.

    A member onto a directory an earlier one implies answers as onto an existing
    directory (``invalid_path``), one below an earlier member's file as below an
    existing file (``destination_exists``). Duplicate members stay admitted (the last
    one wins). Pure, so the extract runs it on the archive pool.
    """

    tree: _TargetTree = {}
    for target in targets:
        _refuse_root(target)
        *folders, name = PurePosixPath(target).parts
        node = tree
        for folder in folders:
            if folder not in node:
                node[folder] = {}
            below = node[folder]
            if below is None:
                raise FileAlreadyExistsError(target)
            node = below
        if node.get(name) is not None:
            raise InvalidFilePathError(target)
        node[name] = None
    return tree


async def _refuse_unwritable_targets(
    file_store: FileStore,
    community_id: CommunityId,
    server_id: ServerId,
    tree: _TargetTree,
) -> None:
    """Refuse an extract whose member the store would refuse, before any write.

    The store refuses a file written onto the root or an existing directory
    (``invalid_path``), and one below an existing file (``destination_exists``), only
    when the write reaches that member, after the members before it were written. Judged
    here against the store as it stands, one such member refuses the whole extract with
    nothing written. Each path of ``tree`` (:func:`_target_tree`) is probed once,
    however many members share it, and none below a path where nothing is.
    """

    pending = [("", tree)]
    while pending:
        parent, node = pending.pop()
        for name, below in node.items():
            path = parent + name
            if not await file_store.path_exists(
                community_id=community_id, server_id=server_id, rel_path=path
            ):
                continue
            try:
                await file_store.list_dir(
                    community_id=community_id, server_id=server_id, rel_path=path
                )
            except ServerFileNotFoundError:
                if below is not None:
                    raise FileAlreadyExistsError(path) from None
                continue
            if below is None:
                raise InvalidFilePathError(path)
            pending.append((path + "/", below))


def _check_entry_path(name: str) -> None:
    parts = name.split("/")
    if name.startswith("/") or ".." in parts:
        raise InvalidFilePathError(name)


def _read_capped(
    reader: IO[bytes], total: int, max_bytes: int, out: IO[bytes] | None
) -> int:
    """Drain a member stream in chunks, raising once the cumulative cap is crossed.

    ``total`` is the bytes already accounted for across prior members; the running sum
    is checked after every chunk, so a single member that inflates past the budget
    aborts mid-decompression rather than being fully materialized first. Counting actual
    bytes is defence in depth, not a guard against a lying header: neither reader
    delivers more than the member's parsed size. ``tarfile`` stops at ``member.size``
    (for a GNU sparse member, the declared real size, not the header's size field).
    ``zipfile`` stops at the central directory's ``file_size`` and ignores the local
    header's sizes. Each chunk is written to ``out`` when one is given, and dropped
    otherwise. Returns the new total.
    """

    while True:
        chunk = reader.read(_DECOMPRESS_CHUNK_BYTES)
        if not chunk:
            return total
        total += len(chunk)
        if total > max_bytes:
            raise ArchiveTooLargeError(str(total))
        if out is not None:
            out.write(chunk)


def _zip_entries(
    content: BinaryIO, *, max_bytes: int, max_entries: int, out: IO[bytes] | None
) -> Iterator[tuple[str, int]]:
    total = 0
    count = 0
    # Before the zip is opened, which builds an entry per directory record. A body that
    # is no zip is left to ``ZipFile``, which refuses it.
    if zipfile.is_zipfile(content) and has_a_costly_directory(content, max_entries):
        raise ArchiveTooLargeError(str(directory_bytes(content)))
    with zipfile.ZipFile(content) as zf:
        for info in zf.infolist():
            # Every member counts, a directory too, as on the tar.gz path.
            count += 1
            if count > max_entries:
                raise ArchiveTooLargeError(str(count))
            if info.is_dir():
                continue
            _check_entry_path(info.filename)
            # A zip can encode a symlink in the external-attrs unix mode; refuse
            # any member whose type bits are set to a non-regular type (a symlink,
            # device, fifo). An entry that carries only permission bits (no
            # type bits, the common case) is a plain file and passes.
            file_type = (info.external_attr >> 16) & 0o170000
            if file_type not in (0, 0o100000):
                raise InvalidFilePathError(info.filename)
            # Stream the member instead of zf.read(info): zf.read decompresses the whole
            # member into memory before any size check, so one high-ratio entry could
            # OOM the process before the cap trips. ``open_member`` holds a bzip2 or
            # LZMA read to the size asked for, as ``zipfile`` holds a deflate one.
            with open_member(zf, content, info) as reader:
                read = _read_capped(reader, total, max_bytes, out)
            size, total = read - total, read
            yield info.filename, size


def _tar_gz_entries(
    content: BinaryIO, *, max_bytes: int, max_entries: int, out: IO[bytes] | None
) -> Iterator[tuple[str, int]]:
    total = 0
    count = 0
    content.seek(0)
    with (
        GzipReader(content, close_source=False) as gz,
        tarfile.TarFile(
            fileobj=(
                stream := EndCheckedReader(
                    CappedReader(gz, max_bytes), header_limits=UPLOAD_HEADER_LIMITS
                )
            ),
            mode="r",
            tarinfo=HeaderCheckedTarInfo,
            stream=True,
        ) as tf,
    ):
        for member in stream.members(tf):
            # Every member counts, a directory too: the walk reads each one.
            count += 1
            if count > max_entries:
                raise ArchiveTooLargeError(str(count))
            if member.isdir():
                continue
            # Only regular files are materialized; a symlink/hardlink/device/fifo
            # member is refused (the tar analogue of the zip symlink check).
            if not member.isreg():
                raise InvalidFilePathError(member.name)
            _check_entry_path(member.name)
            handle = tf.extractfile(member)
            # The CappedReader counts what is decompressed. This counts what is
            # extracted, which for a sparse member includes the holes tarfile
            # fills with zeros and never decompresses.
            read = (
                total if handle is None else _read_capped(handle, total, max_bytes, out)
            )
            size, total = read - total, read
            yield member.name, size
        for _chunk in stream.read_past_end_marker():
            pass


@dataclass(frozen=True)
class UploadFile:
    """Upload a file (or extract an archive) to the authoritative copy (file:edit).

    At rest only: an upload republishes the authoritative copy, so a running server is
    :class:`ServerFilesUnsettledError` (the edge returns 409). The target directory and
    the filename are traversal-validated before any write; with ``extract``, each
    archive member is validated per entry (zip-slip defence) and the total extracted
    size is capped. No target may land UNDER the root ``server.properties`` name (422
    ``platform_managed_path``): the write would create the name as a directory. Nor may
    a member land on the root or a directory, or below a file, that the store holds or
    an earlier member creates: every member is judged before the first write.

    Versioning: each write over an existing file captures a version exactly as
    :class:`WriteFile` does. An archive extract therefore captures one per member that
    replaces a file.

    ``content`` is the request's spooled upload, which the request owns. A plain upload
    is written from it a chunk at a time. An extract reads it on the archive pool, and
    decompresses its members into an :class:`ArchiveSpill`, from which each is written.
    So what an upload holds in memory does not grow with its size. Only an upload
    landing on the root ``server.properties`` is read, up to the guard's cap, for that
    guard.
    """

    uow: UnitOfWork
    file_store: FileStore
    # The size / entry-count caps are fields (not bare constants) so a test can
    # inject tiny caps and trip the decompression-bomb guards with a small
    # archive, rather than building a multi-GiB fixture. Production wiring uses
    # the defaults.
    max_bytes: int = MAX_UPLOAD_BYTES
    max_entries: int = MAX_ARCHIVE_ENTRIES
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # The deployment's public base URL, which a start renders the assigned pack's
    # ``resource-pack`` line with: the platform-key guard models that line.
    public_base_url: str = ""

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        dir_path: str,
        filename: str,
        content: BinaryIO,
        extract: bool,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        size = size_of(content)
        if size > self.max_bytes:
            raise FileTooLargeError(str(size))
        self.file_store.validate_rel_path(dir_path)
        _check_entry_path(filename)
        # Every file the upload writes records the same origin.
        origin = VersionOrigin(actor_id=actor_id, operation=ops.FILE_UPLOAD)

        # Another community's server is not found before the lock.
        async with self.uow:
            server_type = (
                await load_server(self.uow, community_id, server_id)
            ).server_type
        targets: _TargetTree = {}
        properties: list[SpilledMember] = []
        with ArchiveSpill() if extract else nullcontext(None) as spill:
            if spill is not None:
                # Both reads of the archive run before the lock. Each can queue on the
                # pool behind other servers' validations, and a lock held meanwhile
                # turns every lifecycle operation on this server away with 409
                # server_busy. Their verdicts depend on the body, the member paths and
                # the server's type, which never changes, so nothing that runs under the
                # lock in between can change them. The checks that read the store run
                # under the lock.
                #
                # Validate the whole archive (traversal / symlink / size / entry-count)
                # in a dry-run pass BEFORE writing anything: a mid-archive rejection
                # then leaves no partially-written versioned files. A crafted archive
                # that passes the dry run costs as much again in the second pass. Both
                # passes run on the archive-validation pool: decompression is CPU-bound,
                # so on the event loop it would block every other request, and on the
                # default executor a few such uploads would starve everything else that
                # runs there.
                await run_archive_validation(
                    _validate_archive,
                    filename,
                    content,
                    max_bytes=self.max_bytes,
                    max_entries=self.max_entries,
                )

                # Guard every extracted entry by its JOINED target before writing, so a
                # single offending member rejects the whole archive cleanly: the managed
                # jars, a directory at the root server.properties, the reserved names
                # and the name rule, and a member that clashes with one before it. The
                # scan runs on the pool too, with the read that spills the entries: it
                # is per member, and on the event loop it would block every other
                # request.
                def judged_entries(
                    spill: ArchiveSpill,
                ) -> tuple[_TargetTree, list[SpilledMember]]:
                    spill.fill(
                        filename,
                        content,
                        max_bytes=self.max_bytes,
                        max_entries=self.max_entries,
                    )
                    for member in spill.members:
                        _judge_extract_target(
                            self.file_store,
                            server_type,
                            _join(dir_path, member.path),
                            member.size,
                        )
                    return _target_tree(
                        _join(dir_path, member.path) for member in spill.members
                    ), [
                        member
                        for member in spill.members
                        if _is_root_server_properties(_join(dir_path, member.path))
                    ]

                with refuse_full_temp_dir(
                    "files upload extract", "spilling the archive's members"
                ):
                    targets, properties = await run_archive_validation(
                        judged_entries, spill
                    )
            # Hold the per-server lifecycle lock across the at-rest check and the
            # (multi-file) republish so a concurrent start cannot race the upload
            # writing into the authoritative copy.
            async with self.lifecycle_lock.hold(server_id) as lock:
                async with self.uow:
                    server = await load_server(self.uow, community_id, server_id)
                    # An extract writes the root file through its members.
                    pack = await _seeded_pack(
                        self.uow,
                        server_id,
                        _PROPERTIES_REL_PATH
                        if properties
                        else _join(dir_path, filename),
                        self.public_base_url,
                    )
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)

                _guard_content_dir(server.server_type, _join(dir_path, filename))

                if spill is not None:
                    # A member landing on the root server.properties is a write of that
                    # file, so it faces the same platform-key guard, against ONE
                    # baseline read taken before any write, so an offending member
                    # refuses the whole archive with nothing written. The guard refuses
                    # more than MAX_EDIT_BYTES, so no more than that and one byte is
                    # read.
                    properties_baseline: bytes | None = None
                    for member in properties:
                        if properties_baseline is None:
                            properties_baseline = await _current_properties(
                                self.file_store, community_id, server_id
                            )
                        incoming = await asyncio.to_thread(
                            spill.read, member, MAX_EDIT_BYTES + 1
                        )
                        # The server must still be able to start on it.
                        await _refuse_properties_past_start(
                            incoming, game_port=server.game_port
                        )
                        await _refuse_platform_key_change(
                            properties_baseline,
                            incoming,
                            at_rest=True,
                            seeded=server.game_port is not None,
                            resource_pack=pack,
                        )
                    # A member landing on the root or a directory, or below a file, is
                    # refused by the store only at its own write: judge them all against
                    # the store first. A folder marker is judged at its own path: like a
                    # file there, its make-dir needs the folder to be, or become, a
                    # directory.
                    await _refuse_unwritable_targets(
                        self.file_store, community_id, server_id, targets
                    )
                    # Duplicate entry names (two members with the same path) are written
                    # in archive order, so the last occurrence wins, as in a sequence of
                    # plain writes.
                    written: list[str] = []
                    for member in spill.members:
                        # Each member's write relies on the lifecycle lock; a loss stops
                        # the rest.
                        await lock.ensure_held()
                        folder = _marked_folder(
                            _join(dir_path, member.path), member.size
                        )
                        if folder is not None:
                            await self.file_store.make_dir(
                                community_id=community_id,
                                server_id=server_id,
                                rel_path=folder,
                            )
                            continue
                        await self.file_store.write_file(
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=_join(dir_path, member.path),
                            content=spill.open(member),
                            origin=origin,
                        )
                        written.append(_join(dir_path, member.path))
                    await clear_marks_of_unmanaged_files(self.uow, server_id, written)
                    return
                _refuse_dir_at_root_properties(
                    str(PurePosixPath(_join(dir_path, filename)).parent)
                )
                _refuse_reserved_root_name(_join(dir_path, filename))
                _refuse_dir_marker_name(_join(dir_path, filename))
                _refuse_unnamable(_join(dir_path, filename), is_dir=False)
                if _is_root_server_properties(_join(dir_path, filename)):
                    # The guards refuse more than MAX_EDIT_BYTES, so no more than
                    # that and one byte is read.
                    incoming = await asyncio.to_thread(
                        _read_head, content, MAX_EDIT_BYTES + 1
                    )
                    # The server must still be able to start on it.
                    await _refuse_properties_past_start(
                        incoming, game_port=server.game_port
                    )
                    await _guard_at_rest_properties(
                        self.file_store,
                        community_id=community_id,
                        server_id=server_id,
                        rel_path=_join(dir_path, filename),
                        incoming=incoming,
                        seeded=server.game_port is not None,
                        resource_pack=pack,
                    )
                # The write relies on the lifecycle lock.
                await lock.ensure_held()
                content.seek(0)
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=_join(dir_path, filename),
                    content=content,
                    origin=origin,
                )
                await clear_marks_of_unmanaged_files(
                    self.uow, server_id, [_join(dir_path, filename)]
                )


def _read_head(content: BinaryIO, size: int) -> bytes:
    """The first ``size`` bytes of ``content``, or all of it if shorter."""

    content.seek(0)
    return content.read(size)


def file_download_grant_resource(
    community_id: uuid.UUID, server_id: uuid.UUID, path: str
) -> str:
    """The opaque resource string a file download grant is bound to.

    ``path`` is the *decoded* ``?path=`` query value, bound verbatim and compared
    by exact string equality — no normalisation. The binding is containment, not
    a privilege boundary: ``file:read`` is server-scoped, so substituting one path
    for another grants nothing the holder could not mint directly. A grant for
    ``world`` therefore cannot redeem ``world/../other`` (the strings differ, so
    it fails closed), and a non-canonical spelling of the same path fails to
    redeem too — which is fine, because the Web UI only ever redeems the URL the
    mint returned. Traversal is rejected on redemption by ``RelPath`` regardless.

    Normalising before binding would buy only tolerance of spellings no client
    produces. The identity Port treats this as an opaque string.
    """

    return f"file-download:{community_id}:{server_id}:{path}"


@dataclass(frozen=True)
class DownloadFile:
    """Download a file (bytes) or a directory (zip stream) at rest (file:read).

    At rest only: the download reads the authoritative copy, so a running server
    is :class:`ServerFilesUnsettledError` (the edge returns 409). A file path
    yields its bytes; a directory path yields a zip byte stream of the subtree
    built incrementally over the Storage read stream (bounded memory).
    """

    uow: UnitOfWork
    file_store: FileStore

    async def file_stream(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        # A single-file download streams the file in bounded chunks: a file on disk may
        # be arbitrarily large (e.g. a world region exceeding the upload cap), so it
        # must never be buffered whole in RAM. The seam's per-file stream resolves +
        # locates the file on first iteration and surfaces ServerFileNotFoundError
        # there.
        await self._require_at_rest(community_id, server_id)
        return self.file_store.open_file_stream(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )

    async def file_size(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> int | None:
        """Return the file's size for a Content-Length header, or ``None``.

        Reads the cheap parent listing (no file bytes) to find the entry's size; a path
        the listing cannot resolve cheaply (the working-set root has no parent, or a
        listing miss) yields ``None`` so the edge falls back to chunked transfer rather
        than failing. The actual bytes still flow through :meth:`file_stream`; this is
        only the optional length hint.
        """

        await self._require_at_rest(community_id, server_id)
        # Split as the store resolves the path, so ``world/level.dat/.`` looks for
        # ``level.dat`` in ``world``.
        normalized = PurePosixPath(rel_path)
        try:
            entries = await self.file_store.list_dir(
                community_id=community_id,
                server_id=server_id,
                rel_path=str(normalized.parent),
            )
        except ServerFileNotFoundError:
            return None
        for entry in entries:
            if (
                entry.name == normalized.name
                and entry.kind is not FileEntryKind.DIRECTORY
            ):
                return entry.size
        return None

    async def dir_zip(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> AsyncIterator[bytes]:
        await self._require_at_rest(community_id, server_id)
        return self.file_store.download_dir(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )

    async def is_dir(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> bool:
        """Resolve whether ``rel_path`` names a directory (file vs. dir dispatch).

        Asks the store about the path itself (:func:`_path_is_dir`) rather than trusting
        the caller, so the edge can pick the file/zip branch. A path that resolves to
        neither raises :class:`ServerFileNotFoundError`.
        """

        await self._require_at_rest(community_id, server_id)
        return await _path_is_dir(self.file_store, community_id, server_id, rel_path)

    async def _require_at_rest(
        self, community_id: CommunityId, server_id: ServerId
    ) -> None:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
        if not server.is_at_rest():
            raise ServerFilesUnsettledError(str(server_id.value))


async def _path_is_dir(
    file_store: FileStore,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
    *,
    treat_symlink_as_file: bool = False,
) -> bool:
    """Resolve whether ``rel_path`` is a directory (vs a file), at rest.

    The root is always a directory, yet it is still listed, so a store outage
    raises for it as for any other path; otherwise a successful ``list_dir`` means a
    directory, and a :class:`ServerFileNotFoundError` from it falls back to
    confirming a file (re-raising if that is missing too). Validates the path
    first. :meth:`DownloadFile.is_dir` resolves its file/zip branch through this
    same function, so the download, the delete and the rename cannot disagree
    about what a path IS.

    The fallback confirms the file from the per-file STREAM, not from
    :meth:`FileStore.read_file`. The stream resolves and locates the file on its first
    iteration, so pulling one chunk — or hitting a clean EOF for an empty file — settles
    it, while a read would materialize the whole object to learn one bit.

    The question stays "can this be read as a file", never "is this NAME taken".
    :meth:`FileStore.path_exists` answers the latter and is the wrong probe here, by a
    case that reaches this branch: a SELF-LOOPING symlink. Every other link shape is
    refused by the listing below, but a loop is left literal by the adapter's resolve,
    so no refusal fires and ELOOP lands in the "nothing listable/readable here" errno
    sets — the miss runs, and ``path_exists`` reports the dirent as occupied where every
    read reports the modelled miss. Answering from the name would delete such a link on
    a 404 path and turn a rename's 404 into a 422; the stream agrees with the read on
    ELOOP, so it does neither.

    ``treat_symlink_as_file`` is the one caller-picked exception (the DELETE route): a
    symlink dirent is not a directory (its listing shows a file kind), and delete is the
    one mutation it supports, so the DELETE path asks to have the refusal reported as
    "not a directory" and dispatch to ``delete_file`` rather than propagate the 422. The
    path still resolves in the adapter, which enforces the real invariant: a leaf link
    is unlinked, but a path reaching THROUGH an intermediate link is refused there.
    Every other caller (rename source, download) leaves the default, so the refusal is
    their desired 422.
    """

    if rel_path in ("", "."):
        # Listed only to ask the store: an outage raises here, as it does in the
        # download's zip.
        await file_store.list_dir(
            community_id=community_id, server_id=server_id, rel_path="."
        )
        return True
    file_store.validate_rel_path(rel_path)
    try:
        await file_store.list_dir(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )
        return True
    except ServerFileNotFoundError:
        # Not a directory; confirm it is a readable file (else re-raise). One chunk is
        # enough — the stream locates the file on its first iteration — so a huge file
        # is never buffered whole just to answer this; missing surfaces
        # ServerFileNotFoundError there.
        stream = cast(
            "AsyncGenerator[bytes, None]",
            file_store.open_file_stream(
                community_id=community_id, server_id=server_id, rel_path=rel_path
            ),
        )
        try:
            await stream.__anext__()
        except StopAsyncIteration:
            pass
        finally:
            await stream.aclose()
        return False
    except InvalidFilePathError:
        # A refused path (a symlink at some component) is neither the directory
        # ``list_dir`` would confirm nor the file the stream would — so by default the
        # refusal propagates (rename source / download want that 422). The DELETE route
        # instead treats it as not-a-directory so the delete dispatches to
        # ``delete_file``, where the adapter unlinks a leaf link and still refuses an
        # intermediate one.
        if treat_symlink_as_file:
            return False
        raise


async def _path_exists(
    file_store: FileStore,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
) -> bool:
    """True if anything already occupies ``rel_path`` at rest.

    The never-clobber pre-check for a rename destination, which a rollback also asks. It
    asks about the NAME, not about what the name leads to, so it cannot be composed out
    of the read methods: reading a symlink dirent is refused and so is listing one,
    which would report an occupied name as free and let the rename land on the link's
    target. Answering from the destination's PARENT listing has the same hole one level
    up — the parent may itself be a link, whose listing is that same refusal, while the
    name is still occupied under it.

    The seam therefore answers it directly, resolving exactly as a read does:
    containment first, then a symlink ABOVE the leaf is the refusal rather than
    followed, and the leaf itself is described as itself. A rename whose DESTINATION
    names a leaf link is thus refused here (the name is occupied), never landing on the
    link's target.
    """

    return await file_store.path_exists(
        community_id=community_id, server_id=server_id, rel_path=rel_path
    )


@dataclass(frozen=True)
class DeleteFile:
    """Delete a file or directory (recursive) at rest (file:edit).

    At rest only: a delete mutates the authoritative copy, so a running server is
    :class:`ServerFilesUnsettledError` (the edge returns 409). The path is resolved to a
    file or a directory and dispatched to the matching seam method; a missing path is
    :class:`ServerFileNotFoundError` (404). A file delete retains the prior content as a
    version (reversible); a directory delete does not (backups cover whole-subtree
    recovery), nor does the delete of a symlink.
    """

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: str,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        _refuse_root(rel_path)
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the at-rest check and the delete so
        # a concurrent start cannot race the mutation.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
            if not server.is_quiescent():
                raise server.not_quiescent_error(ServerFilesUnsettledError)

            # The content directory's own name waits for the probe.
            content_dir_name = _names_content_dir(server.server_type, rel_path)
            if not content_dir_name:
                _guard_content_dir(server.server_type, rel_path)

            # A leaf symlink is deletable even though its listing is refused: route its
            # probe to ``delete_file`` rather than propagate the 422. The adapter still
            # refuses a path through an intermediate link.
            is_dir = await _path_is_dir(
                self.file_store,
                community_id,
                server_id,
                rel_path,
                treat_symlink_as_file=True,
            )
            if is_dir and content_dir_name:
                raise ContentDirProtectedError(rel_path)
            if is_dir:
                # A DIRECTORY named server.properties (possible only while the real file
                # is absent) carries no keys, and a baseline read of it would raise — so
                # the guard is the file branch's alone. The delete relies on the
                # lifecycle lock.
                await lock.ensure_held()
                await self.file_store.delete_dir(
                    community_id=community_id, server_id=server_id, rel_path=rel_path
                )
            else:
                # Deleting the root server.properties destroys every key in it. Guarding
                # against ``b""`` asks exactly that: does removing the file change a
                # platform key? A file with no platform key but ``rcon.password``, which
                # is not compared at rest, still deletes, and a leaf symlink standing in
                # for it refuses (its baseline is unreadable, so the removal cannot be
                # shown to be key-free).
                await _guard_at_rest_properties(
                    self.file_store,
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=rel_path,
                    incoming=b"",
                    seeded=server.game_port is not None,
                    # No line of the file is left for a start to read after a
                    # seed's pack lines.
                    resource_pack=None,
                )
                # The delete relies on the lifecycle lock.
                await lock.ensure_held()
                await self.file_store.delete_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=rel_path,
                    origin=VersionOrigin(actor_id=actor_id, operation=ops.FILE_DELETE),
                )


def _judge_made_dir(file_store: FileStore, rel_path: str) -> None:
    """Refuse a directory no make-dir may create, before any write (pure).

    The make-dir's own judgment, which an extract's folder marker
    (:func:`_marked_folder`) is held to as well.
    """

    file_store.validate_rel_path(rel_path)
    # The root directory always exists, so no make-dir creates it.
    _refuse_root(rel_path)
    _refuse_dir_at_root_properties(rel_path)
    _refuse_reserved_root_name(rel_path)
    _refuse_dir_marker_name(rel_path)
    _refuse_unnamable(rel_path, is_dir=True)
    if path_size(rel_path)[1] > MAX_MADE_DIRECTORY_PATH_BYTES:
        raise InvalidFilePathError(rel_path, reason=PATH_TOO_LONG)


@dataclass(frozen=True)
class MakeDir:
    """Create an (empty) directory at rest (file:edit).

    At rest only (running -> 409). The path is traversal-validated; the root path
    (``.``/empty) is rejected with 422 since the root always exists, and the root
    ``server.properties`` path is rejected with 422 ``platform_managed_path`` since a
    directory there breaks the platform's own writes. Both backends materialize the
    directory (fs: real empty directory; object storage: zero-byte ``.dir`` marker). So
    the directory is held to the member-name rule's path cap less the marker's 5 bytes,
    ``path_too_long`` past it, on both backends alike.

    A managed jar is the Plugin API's alone (:func:`_guard_content_dir`), as for every
    other Files mutation.
    """

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        _judge_made_dir(self.file_store, rel_path)
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the at-rest check and the make-dir
        # so a concurrent start cannot race the mutation.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
            if not server.is_quiescent():
                raise server.not_quiescent_error(ServerFilesUnsettledError)
            _guard_content_dir(server.server_type, rel_path)
            # The write relies on the lifecycle lock.
            await lock.ensure_held()
            await self.file_store.make_dir(
                community_id=community_id, server_id=server_id, rel_path=rel_path
            )


async def _refuse_unstorable_subtree(
    file_store: FileStore,
    community_id: CommunityId,
    server_id: ServerId,
    from_path: str,
    to_path: str,
) -> None:
    """Refuse a directory move the member-name rule refuses below it.

    Moving ``from_path`` to ``to_path`` names everything below it anew: each
    name is the destination plus its path below the source. The destination
    itself is :func:`_refuse_renamed`'s; these are judged as it is, each limit
    only when the destination grows what it bounds: the deepest directory below
    when it has more components than the source, the longest path below when it
    has more bytes. One it does not grow makes no name deeper, or longer, than
    one already there, so a tree already too deep still moves to a longer name
    at its own level. When neither grows nothing is measured. Otherwise the
    subtree's extent is measured as stored and judged after the destination. The
    names themselves do not change, so their characters are not asked about: a
    name no path can spell moves with the rest.

    The measure goes no deeper than the level at which a directory below would
    put the destination's subtree past the depth bound: a directory found there
    decides the depth, and nothing below it can change the answer. So an fs walk
    holds at most 128 descriptors and a listing's, however deep the tree, and the
    names below that level, all of them past the bound once moved and already
    past it unless the move deepens them, are not measured for their length.
    """

    to_components, to_bytes = path_size(to_path)
    from_components, from_bytes = path_size(from_path)
    deeper, longer = to_components > from_components, to_bytes > from_bytes
    if not deeper and not longer:
        return
    extent = await file_store.subtree_extent(
        community_id=community_id,
        server_id=server_id,
        rel_path=from_path,
        max_depth=max(MAX_DIRECTORY_DEPTH + 1 - to_components, 1),
    )
    # A limit with no name below to judge, or one the destination does not grow,
    # is passed a zero, which it admits.
    reason = extent_refusal(
        directories=to_components + extent.depth if deeper and extent.depth else 0,
        path_bytes=to_bytes + 1 + extent.longest if longer and extent.longest else 0,
    )
    if reason is not None:
        raise InvalidFilePathError(to_path, reason=reason)


@dataclass(frozen=True)
class RenameFile:
    """Rename/move a file or directory at rest (file:edit).

    At rest only (running -> 409). Both paths are traversal-validated and the root
    is not a source (422); a missing source is
    :class:`ServerFileNotFoundError` (404) and an existing destination is
    :class:`FileAlreadyExistsError` (409): rename never clobbers, so a typo cannot
    silently overwrite data.

    **File rename** delegates to :meth:`FileStore.rename_file`, which moves the file
    without buffering its content in memory and without version capture (a rename does
    not change the content).

    **Directory rename** delegates to :meth:`FileStore.rename_dir`, which, like
    :meth:`FileStore.delete_dir`, captures no per-file version. Both moves are atomic on
    fs (``os.rename``) and a copy+delete on object storage. A destination below the
    source itself is 422 ``invalid_path`` on either backend, with nothing moved. Its
    DESTINATION may not be the root ``server.properties`` path (422
    ``platform_managed_path``); moving a directory already standing there AWAY is the
    cleanup path and stays open. A FILE rename shares the refusal for a destination
    UNDER that name, which ``rename_file`` would create the name as a directory for.
    """

    uow: UnitOfWork
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # The deployment's public base URL, which a start renders the assigned pack's
    # ``resource-pack`` line with: the platform-key guard models that line.
    public_base_url: str = ""

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        self.file_store.validate_rel_path(from_path)
        self.file_store.validate_rel_path(to_path)
        # Only the source: a root destination is an existing one, so it stays the
        # never-clobber refusal below.
        _refuse_root(from_path)
        # Only the destination: moving a marker-named entry AWAY is how one that stands
        # there is cleared.
        _refuse_reserved_root_name(to_path)
        _refuse_dir_marker_name(to_path)
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the at-rest check and the move so a
        # concurrent start cannot race it.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                pack = await _seeded_pack(
                    self.uow, server_id, to_path, self.public_base_url
                )
            if not server.is_quiescent():
                raise server.not_quiescent_error(ServerFilesUnsettledError)

            # The content directory's own name waits for the probe.
            from_content_dir = _names_content_dir(server.server_type, from_path)
            if not from_content_dir:
                _guard_content_dir(server.server_type, from_path)
            _guard_content_dir(server.server_type, to_path)

            is_dir = await _path_is_dir(
                self.file_store, community_id, server_id, from_path
            )
            if is_dir and from_content_dir:
                raise ContentDirProtectedError(from_path)

            if from_path == to_path:
                # A no-op rename onto itself: _path_is_dir already confirmed the
                # source exists (404 if not). Return without rewriting.
                return

            # The name rule on the destination, before the store is asked about it: a
            # name no backend can hold is not one to look up.
            _refuse_renamed(from_path, to_path, is_dir=is_dir)

            if await _path_exists(self.file_store, community_id, server_id, to_path):
                raise FileAlreadyExistsError(to_path)

            if is_dir:
                # A directory cannot move below itself: fs rename(2) fails on it and the
                # object copy loop would nest the subtree in itself.
                if PurePosixPath(from_path) in PurePosixPath(to_path).parents:
                    raise InvalidFilePathError(to_path)
                _refuse_dir_at_root_properties(to_path)
                # Every name the move creates below the destination.
                await _refuse_unstorable_subtree(
                    self.file_store, community_id, server_id, from_path, to_path
                )
                # The move relies on the lifecycle lock.
                await lock.ensure_held()
                await self.file_store.rename_dir(
                    community_id=community_id,
                    server_id=server_id,
                    from_path=from_path,
                    to_path=to_path,
                )
            else:
                # A file rename creates its destination's parents too, so a destination
                # UNDER the name leaves a directory there: the same refusal the
                # directory branch above makes.
                _refuse_dir_at_root_properties(str(PurePosixPath(to_path).parent))
                # Both ends of a file rename are writes to the root server.properties.
                # Renaming it AWAY removes its keys, exactly like a delete. Renaming
                # another file ONTO the name publishes that file's bytes there — the
                # delete-then-rename pair is otherwise a complete bypass of the PUT
                # guard. The destination is always absent by here (never-clobber 409'd
                # an occupied one above), so the source is compared against an empty
                # baseline.
                await _guard_at_rest_properties(
                    self.file_store,
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=from_path,
                    incoming=b"",
                    seeded=server.game_port is not None,
                    # No line of the file is left for a start to read after a
                    # seed's pack lines.
                    resource_pack=None,
                )
                if _is_root_server_properties(to_path):
                    # The guards cap what they parse, so an oversized source is
                    # 413 rather than scanned key by key.
                    source = await self.file_store.read_file(
                        community_id=community_id,
                        server_id=server_id,
                        rel_path=from_path,
                    )
                    # The server must still be able to start on it.
                    await _refuse_properties_past_start(
                        source, game_port=server.game_port
                    )
                    await _guard_at_rest_properties(
                        self.file_store,
                        community_id=community_id,
                        server_id=server_id,
                        rel_path=to_path,
                        incoming=source,
                        seeded=server.game_port is not None,
                        resource_pack=pack,
                    )
                # The move relies on the lifecycle lock.
                await lock.ensure_held()
                await self.file_store.rename_file(
                    community_id=community_id,
                    server_id=server_id,
                    from_path=from_path,
                    to_path=to_path,
                )
                await clear_marks_of_unmanaged_files(self.uow, server_id, [to_path])


# What ended a search before it covered the tree: its result cap, its cap on files
# scanned, or its time limit.
SearchLimit = Literal["results", "files", "time"]


@dataclass(frozen=True)
class SearchResult:
    """A bounded list of matching paths plus the limit that ended the search, if any.

    Only a narrower query gets past ``results``; it stops at the other two as well.
    """

    paths: list[str]
    stopped_by: SearchLimit | None

    @property
    def truncated(self) -> bool:
        return self.stopped_by is not None


@dataclass(frozen=True)
class SearchFiles:
    """Search the authoritative copy by name or content at rest (file:read).

    At rest only (running -> 409): search reads the authoritative Storage copy.
    ``by="name"`` matches a case-insensitive substring of each entry's *basename*
    (substring, not glob). ``by= "content"`` scans each file's raw bytes for the
    UTF-8-encoded query as a plain byte substring (case-sensitive), skipping any file
    whose *listed* size exceeds :data:`MAX_SEARCH_FILE_BYTES` — gated before any read,
    so a bulk binary / multi-GiB region file is never pulled into memory (a content
    search is for text configs). Results are bounded to ``max_results`` (capped at
    :data:`MAX_SEARCH_RESULTS`) and the whole walk is bounded to
    :data:`MAX_SEARCH_SCANNED` files and :data:`MAX_SEARCH_SECONDS`; hitting any bound
    names it in ``stopped_by`` rather than erroring (a partial result is still useful).

    A name hit is a dirent the listing shows too, including one that names nothing
    fetchable: it is returned rather than filtered out, so the search and the file
    browser describe the same tree, and fetching the hit gets what fetching that entry
    from the browser gets — the read seam's refusal. Containment is decided first, on
    the resolved target: a link resolving outside the working set is refused as an
    escape (422 ``invalid_path``) whether or not its target exists, and one resolving
    inside is refused as a symlink (422 ``symlink_refused``) whether it dangles or names
    a real file. The search and the browser differ on one name: on fs a ``.dir`` file is
    a hit, though the browser does not list it (:func:`_is_dir_marker`).
    """

    uow: UnitOfWork
    file_store: FileStore
    max_file_bytes: int = MAX_SEARCH_FILE_BYTES
    max_scanned: int = MAX_SEARCH_SCANNED
    max_seconds: float = MAX_SEARCH_SECONDS

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        query: str,
        by: str,
        max_results: int,
    ) -> SearchResult:
        if by not in ("name", "content"):
            raise InvalidFilePathError(by)
        await self._require_at_rest(community_id, server_id)
        paths: list[str] = []
        try:
            async with (
                asyncio.timeout(self.max_seconds) as limit,
                self.file_store.open_search_view(
                    community_id=community_id, server_id=server_id
                ) as view,
            ):
                stopped_by = await self._search(
                    view,
                    server_id,
                    query,
                    by,
                    min(max_results, MAX_SEARCH_RESULTS),
                    paths,
                )
        except TimeoutError:
            if not limit.expired():
                raise
            stopped_by = "time"
        return SearchResult(paths=paths, stopped_by=stopped_by)

    async def _search(
        self,
        view: FileSearchView,
        server_id: ServerId,
        query: str,
        by: str,
        limit: int,
        paths: list[str],
    ) -> SearchLimit | None:
        """Add the matches to ``paths``; the cap that ended the search, if any."""

        name_needle = query.lower()
        content_needle = query.encode("utf-8")
        scanned = 0
        async for rel_path, name, size in self._walk(view, server_id):
            if scanned >= self.max_scanned:
                # The aggregate scan budget is spent: stop the walk and report a
                # partial result rather than reading the whole tree.
                return "files"
            scanned += 1
            if by == "name":
                # A hit even when the read seam would refuse it, as it refuses a
                # symlink: see the class docstring.
                matched = name_needle in name.lower()
            else:
                matched = await self._content_matches(
                    view, server_id, rel_path, size, content_needle
                )
            if not matched:
                continue
            if len(paths) >= limit:
                return "results"
            paths.append(rel_path)
        return None

    async def _walk(
        self, view: FileSearchView, server_id: ServerId
    ) -> AsyncIterator[tuple[str, str, int]]:
        """Yield ``(rel_path, basename, size)`` for every file, depth-first."""

        stack = ["."]
        while stack:
            current = stack.pop()
            # A directory listed by its parent can be deleted before the walk descends
            # into it: a search holds no lock, so that is ordinary rather than
            # exceptional. Skip the vanished directory and keep walking — aborting would
            # cost the operator every other match. Only the modelled miss is skipped; an
            # I/O failure still surfaces. The skip is silent: a search result is already
            # a point-in-time snapshot (it can come back ``truncated``), and one log
            # line per vanished directory would be unbounded noise during exactly the
            # bulk delete that provokes it.
            #
            # A listed directory the listing then REFUSES rather than misses, one that
            # has become a symlink, is skipped too — the same trade — but logged with
            # its reason: unlike the delete race it is a standing misconfiguration an
            # operator has to go remove, and it cannot arrive through any supported
            # write.
            try:
                entries = await view.list_dir(current)
            except ServerFileNotFoundError:
                continue
            except InvalidFilePathError as exc:
                _LOG.warning(
                    "file search: server %s: directory %r is refused (%s); skipping",
                    server_id.value,
                    current,
                    exc.reason,
                )
                continue
            base = "" if current == "." else current
            for entry in entries:
                child = f"{base}/{entry.name}" if base else entry.name
                if entry.kind is FileEntryKind.DIRECTORY:
                    stack.append(child)
                else:
                    yield child, entry.name, entry.size

    async def _content_matches(
        self,
        view: FileSearchView,
        server_id: ServerId,
        rel_path: str,
        size: int,
        needle: bytes,
    ) -> bool:
        # Gate on the already-listed entry size BEFORE reading: skip a bulk binary /
        # huge file without ever pulling it into memory (the per-file cap's point).
        if size > self.max_file_bytes:
            return False
        # A listing describes every dirent, including ones that name no readable
        # file: a file deleted between the listing and its read is a miss. Such an
        # entry simply matches nothing — failing the whole search over it would
        # cost the operator every other match.
        #
        # A dirent the read REFUSES rather than misses, a symlink, dangling ones
        # included, matches nothing either. It is logged with its reason, unlike the
        # miss, because it is a standing misconfiguration an operator has to go remove
        # rather than an ordinary race.
        try:
            data = await view.read_file(rel_path)
        except ServerFileNotFoundError:
            return False
        except InvalidFilePathError as exc:
            _LOG.warning(
                "file search: server %s: %r is refused (%s); skipping",
                server_id.value,
                rel_path,
                exc.reason,
            )
            return False
        return needle in data

    async def _require_at_rest(
        self, community_id: CommunityId, server_id: ServerId
    ) -> None:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
        if not server.is_at_rest():
            raise ServerFilesUnsettledError(str(server_id.value))
