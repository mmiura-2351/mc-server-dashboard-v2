"""Whole-server ZIP export / import use cases.

Move a whole server in and out as a ZIP archive: the export streams the
authoritative working set plus an ``export_metadata.json`` descriptor; the import
parses that descriptor, validates and creates a fresh server row, and publishes
the archive contents as the new server's initial working set.

- **Export** streams through ``FileStore.export_dir``, so the zip is built incrementally
  and peak memory is bounded by one in-flight file. Export is at-rest only (running ->
  :class:`ServerFilesUnsettledError` -> 409): the authoritative copy is only
  well-defined at rest, matching the download posture. ``exported_at`` reads the
  :class:`Clock` seam, never the wall clock.
- **Import** composes :class:`CreateServer`, so the version validator and the port
  auto-assign are the ones a create runs, and reads the archive through the hardened
  extraction (``_archive_entries``: zip-slip, size, and entry-count caps). The
  ``export_metadata.json`` member itself is NOT written into the working set. The name
  comes from the request, not the metadata (uniqueness 409 as usual); ``accept_eula`` is
  never implied (the imported working set may carry its own eula.txt). The source's
  ``config``, less the keys only a start writes, its backup retention and its schedules
  travel in the descriptor and become the new row's, the schedules disabled.
- **An archive this system did not export** has no descriptor: the request names its
  server type and version, or the import detects them from the archive, and the archive
  is a server folder or a world. Its jars get their rows as a backup restore's do, from
  the restore's plugin reconcile (``_reconcile_plugins``), run on the server just
  created. Either kind is read from R, the archive's root or its single top-level
  directory, and :class:`_Placement` maps each member to the one path the dry run judges
  and the publish writes.

Failure posture (import): the archive is fully validated (metadata shape AND the
hardened entry checks — zip-slip, size, entry-count, the root ``server.properties`` path
and its size, each member's name under the path rule and the member-name rule, and no
path both a file and a directory, each judged at the path it is written at) BEFORE the
row commits, so a hostile archive is rejected (413/422) with NO server row created. A
committed row can be left behind by a storage failure during the post-commit write pass,
a Bedrock port-allocation failure (window exhaustion or the concurrent-racer backstop)
while re-creating the plugin set, a reconcile that cannot finish, or a lost lifecycle
lock. Each is :class:`WorkingSetSeedFailedError` (503 ``seed_failed``) rather than an
unmapped 500, and leaves a row that cannot start or be exported, as its working set is
only what was written, or its jars have no plugin rows: delete it and create or import
it again. Window exhaustion is its subclass :class:`CreationWithoutBedrockPortError`
(503 ``bedrock_port_range_exhausted``), since a port must be freed first.

Exports in the legacy metadata shape are not read. The current format is documented
in DEPLOYMENT.md Section 11.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import partial
from itertools import pairwise
from pathlib import PurePosixPath
from typing import Any, BinaryIO, cast, get_args

from mc_server_dashboard_api.rfc3339 import serialize_utc
from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.backups import _reconcile_plugins
from mc_server_dashboard_api.servers.application.files import (
    _ZIP_READ_ERRORS,
    MAX_ARCHIVE_ENTRIES,
    MAX_DECOMPRESSED_BYTES,
    MAX_EDIT_BYTES,
    ArchiveSpill,
    SpilledMember,
    _archive_entries,
    _refuse_dir_at_root_properties,
    _refuse_reserved_root_name,
    _refuse_unstorable,
    refuse_full_temp_dir,
)
from mc_server_dashboard_api.servers.application.import_detection import (
    detected_mc_version,
    detected_server_type,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.plugin_cache import (
    ingest_into_cache,
)
from mc_server_dashboard_api.servers.application.plugin_facts import (
    PluginFactsRefresh,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    ParsedManifest,
    stored_manifest,
)
from mc_server_dashboard_api.servers.application.plugins import (
    MAX_PLUGIN_BYTES,
    allocate_bedrock_port_if_geyser,
)
from mc_server_dashboard_api.servers.application.schedules import new_schedule
from mc_server_dashboard_api.servers.application.spooled_upload import (
    hexdigest_off_loop,
    size_of,
)
from mc_server_dashboard_api.servers.application.unfinished import (
    FinishOwedSteps,
    Unfinished,
    finish_owed_steps,
    unfinished,
)
from mc_server_dashboard_api.servers.application.zip_entries import (
    MEMBER_ZIP_BYTES,
    directory_bytes,
    file_faults_kept_apart,
    has_a_costly_directory,
    open_member,
)
from mc_server_dashboard_api.servers.domain.backup_retention import (
    MAX_RETENTION_COUNT,
    RetentionPolicy,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    MAX_PROJECT_ID_CHARS,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.config_bounds import (
    MAX_CONFIG_DEPTH,
    ConfigInvalidShapeError,
    ConfigNullValueError,
    ConfigTooLargeError,
    validate_config,
)
from mc_server_dashboard_api.servers.domain.display_name import fitted_display_name
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CreationWithoutBedrockPortError,
    ExportMetadataTooLargeError,
    ExportTooLargeError,
    ExportTooManyFilesError,
    ExportTooManySchedulesError,
    FileTooLargeError,
    ImportSourceError,
    InvalidExportMetadataError,
    InvalidFilePathError,
    InvalidRetentionPolicyError,
    InvalidScheduleError,
    LifecycleLockLostError,
    PluginCacheStorageUnavailableError,
    PluginReconcileIncompleteError,
    PortAlreadyTakenError,
    PortRangeExhaustedError,
    ServerBusyError,
    ServerCreationIncompleteError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    UnknownServerTypeError,
    UnnamableImportMemberError,
    UnreadableArchiveError,
    UnsupportedPluginServerTypeError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    ExportEntry,
    FileStore,
    StreamedContent,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import HeldLifecycleLock
from mc_server_dashboard_api.servers.domain.next_run_calculator import (
    NextRunCalculator,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    MAX_PLUGIN_FILENAME_BYTES,
    LoaderType,
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
    content_dir_for_server_type,
    is_valid_plugin_filename,
    sanitize_plugin_filename,
    strip_disabled_suffix,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.schedule import (
    DEFAULT_TIMEZONE,
    Schedule,
    ScheduleAction,
    ScheduleId,
)
from mc_server_dashboard_api.servers.domain.server_properties import (
    apply_platform_properties,
    platform_properties_fit,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    SYSTEM_JAR_CONFIG_FIELDS,
    CommunityId,
    ServerId,
    ServerName,
    ServerType,
)

_logger = logging.getLogger(__name__)

# The export-format version (the metadata ``format`` field). Bumped only on a breaking
# change to the descriptor shape; the import refuses any other value so a legacy /
# future archive is rejected loudly rather than misread.
EXPORT_FORMAT_VERSION = 1

# The metadata member name. Carried inside the zip at the root; export writes it
# and import reads + strips it (it never lands in the new working set). A working
# set that already holds a file by this name would collide, so import treats the
# member as metadata only and never materializes it.
EXPORT_METADATA_FILENAME = "export_metadata.json"

# The directory an export carries the jars of client-only mods in. The import puts them
# in the plugin cache and never in the working set, where the server would load them.
_CLIENT_JARS_DIR = "export_client_mods"

# The server.properties member, if present in the archive: import re-applies the
# platform-managed keys to it during publish so an imported server binds its own tracked
# port and its console / graceful-stop path works out of the box, just like a created
# one.
_PROPERTIES_FILENAME = "server.properties"

# An archive with no descriptor is a server folder when it holds ``server.properties``
# at its root, and else a world when it holds this there. A world's members are written
# under ``world/``, the default ``level-name``.
_LEVEL_DAT_FILENAME = "level.dat"
_WORLD_DIR = "world"

# The folder macOS's archiver adds at the root of an archive, beside what it zipped. It
# holds none of a server's files.
_MACOSX_DIR = "__MACOSX"


def _import_upload_bytes(max_decompressed_bytes: int, max_entries: int) -> int:
    """The largest archive an import with these caps reads.

    The archive the export writes of a working set at both caps, in data
    deflate cannot shrink, as world region files are, so that such an export
    uploads again: its members' bytes, what deflate adds to them, 5 bytes a
    stored block of 16 KiB, which a 1,024th of them covers as it does for a
    backup's gzip (``MAX_BACKUP_UPLOAD_BYTES``), and :data:`MEMBER_ZIP_BYTES`
    for each member.
    """

    return (
        max_decompressed_bytes
        + max_decompressed_bytes // 1024
        + max_entries * MEMBER_ZIP_BYTES
    )


# The largest archive the import reads: 8 GiB, the size a backup is held to, plus 8 MiB,
# plus 2 KiB for each of 10,000 members, which is 8,618,803,200 bytes. The import
# route's body limit is this and the envelope.
MAX_IMPORT_UPLOAD_BYTES = _import_upload_bytes(
    MAX_DECOMPRESSED_BYTES, MAX_ARCHIVE_ENTRIES
)

# The cap on the (decompressed) metadata descriptor. The export writes an entry for each
# plugin row, and the entries of the 388 most-downloaded server-side jars on Modrinth
# measured 1,543 bytes on average and 12,678 at the most. So 2 MiB holds about 1,350
# rows of the mean size, or 165 of the largest, beside a real ``config`` of a few
# hundred bytes. An export's descriptor past the cap gives up fields of its largest
# plugin entries (``_EXPORT_TRIMS``), never of its ``config``, and one still past it
# then is refused. The cap also bounds the memory a hostile descriptor takes: the
# crafted ones measured peaked at 91 MiB, and ``ADMITTED_ARCHIVE_UPLOADS`` (4) imports
# are admitted at a time. The member is read in chunks so the guard trips
# mid-decompression, not after.
_MAX_METADATA_BYTES = 2 * 1024 * 1024
_METADATA_CHUNK_BYTES = 16 * 1024

# The most plugin entries the descriptor may carry. The import adds a row for each on
# the event loop, after the server row commits, at a measured 0.06 ms or so a row, so
# 4,000 hold it for about 250 ms. The export writes at least 566 bytes for a row, so 2
# MiB holds at most about 3,700 rows, and the cap refuses none the export writes within
# ``_MAX_METADATA_BYTES``.
_MAX_PLUGIN_ENTRIES = 4000

# The most schedule entries the descriptor may carry, and so the most schedules a server
# may have to export. The import adds a row for each on the event loop, in the
# transaction that adds the server row, at a measured 0.06 ms or so a row. No server at
# this scale has nearly so many, and no bound holds a server's schedules otherwise: 2
# MiB holds about 41,100 of the smallest entry a crafted descriptor can carry.
_MAX_SCHEDULE_ENTRIES = 1000

# The server id the checked schedule entries carry until the import's
# :class:`CreateServer` adds them as the new row's: none is minted before the row is.
_NO_SERVER_YET = ServerId(uuid.UUID(int=0))

# What the export's plugin entries give up, step by step, while its descriptor is past
# ``_MAX_METADATA_BYTES`` (``_fitted_plugin_entries``). Each step is taken by every
# entry it changes before the next one starts. First the versions of the ids an entry
# provides, with its aliases, which matter only with the versions: the copy reads them
# as unknown, so no range finding is made on them. Then
# its dependencies and Minecraft versions, with the findings they made. Last its ids: in
# the copy, a catalog dependency the source met through one of them reads as missing,
# and what matches a row by its mod id, Geyser detection among it, no longer matches
# this one.
_EXPORT_TRIMS: tuple[dict[str, object], ...] = (
    {"provided_versions": {}, "aliases": None},
    {"dependencies": [], "mc_versions": []},
    {"mod_identifier": None, "provides": [], "mod_sides": None},
)

# The values each enum field of an exported plugin entry may hold, when present: the
# domain's enums, which the table's CHECKs mirror.
_PLUGIN_ENUM_FIELDS: dict[str, tuple[str, ...]] = {
    "loader_type": tuple(member.value for member in LoaderType),
    "source": tuple(member.value for member in PluginSource),
    "side": get_args(PluginSide),
}

# The fields of an exported plugin entry a row stores as text or ``NULL``, as the entry
# gives them...
_PLUGIN_TEXT_FIELDS = (
    "description",
    "source_project_id",
    "source_version_id",
    "version_number",
    "checksum_sha512",
    "sha256",
    "mod_identifier",
)
# ...and every field it stores as the entry gives it, the JSON ones included.
# The ``filename`` and the display name are made to fit their rules instead.
_PLUGIN_STORED_FIELDS = (
    *_PLUGIN_TEXT_FIELDS,
    "provides",
    "aliases",
    "mod_sides",
    "provided_versions",
    "dependencies",
    "mc_versions",
    "catalog_dependencies",
)

# The JSON fields of an exported plugin entry, each a list of the type the plugin
# validation and resolution read its items as.
_PLUGIN_LIST_FIELDS: dict[str, type] = {
    "provides": str,
    "dependencies": dict,
    "mc_versions": str,
    "catalog_dependencies": dict,
}

# The deepest a field of an exported plugin entry may nest, a scalar counted as one
# level. What the platform writes nests three at most: a list of strings or a list of
# objects of scalars, as the manifest's dependencies and the catalog's are. 8 is the
# headroom the server config's bound allows too (``MAX_CONFIG_DEPTH``), and far short of
# the about 10,000 levels at which the plugin insert's JSON encoder fails, after the
# server row has committed.
_MAX_PLUGIN_FIELD_DEPTH = 8

# The longest ``sha256`` its column holds, in characters, and the longest
# ``checksum_sha512`` that always fits the index on its column, in UTF-8 bytes: a btree
# row is at most 2,704 bytes, 12 of them not the value's.
_MAX_PLUGIN_SHA256_CHARS = 64
_MAX_PLUGIN_SHA512_BYTES = 2692


@dataclass(frozen=True)
class _Placement:
    """Where an import writes each member of its archive.

    ``top`` is the archive's single top-level directory the import reads the
    server from, ``None`` for the archive's root: R, below. ``world`` writes
    each member below R under ``world/``, as a world's. ``drop_macosx`` leaves
    the root ``__MACOSX/`` out, as an archive with no descriptor has it.
    """

    top: str | None = None
    world: bool = False
    drop_macosx: bool = False

    def destination(self, name: str) -> str | None:
        """The path below the working-set root ``name`` is written at, or
        ``None`` for a member the import leaves out.

        The one mapping of a member's name: the dry run judges each member by
        the path this gives, and the publish writes it there, so the two cannot
        disagree. ``name`` is split into its components, so ``./`` and a
        doubled ``/`` read as the store reads them, and stripping ``top``
        removes a component, never a prefix of the string. A name that leaves
        no component names the root, ``.``, which the dry run refuses.
        """

        parts = PurePosixPath(name).parts
        if self.top is not None:
            if not parts or parts[0] != self.top:
                return None
            parts = parts[1:]
        elif self.drop_macosx and parts and parts[0] == _MACOSX_DIR:
            return None
        if self.world:
            parts = (_WORLD_DIR, *parts)
        return str(PurePosixPath(*parts))


def _top_level_directory(infos: Iterable[zipfile.ZipInfo]) -> str | None:
    """R's directory: the archive's single top-level directory, ``None`` for the
    archive's root.

    The root is R unless it holds no file and exactly one directory other than
    ``__MACOSX``, as an archive of one folder does. A directory counts whether
    a member's name is below it or a directory entry names it, so an empty
    folder beside the folder keeps R at the root. Names are compared byte for
    byte, as every guard compares them.
    """

    directories: set[str] = set()
    for info in infos:
        parts = PurePosixPath(info.filename).parts
        if len(parts) > 1 or (parts and info.is_dir()):
            directories.add(parts[0])
        elif not info.is_dir():
            # A file at the root, or one that names the root itself.
            return None
    directories.discard(_MACOSX_DIR)
    return directories.pop() if len(directories) == 1 else None


def refuse_unpublishable_path(file_store: FileStore, path: str) -> None:
    """Refuse a path the publish of a new server's working set cannot write.

    ``path`` is relative to the working-set root, as the path an import writes a member
    at is (:meth:`_Placement.destination`), and so as a modpack's file is. The checks
    are the ones :func:`_validate_import_archive` documents, which every such path
    passes before the server row is created.
    """

    # The PARENT, because the write materializes exactly that as a directory:
    # ``server.properties`` ITSELF is the legitimate member the platform-key
    # re-apply handles, and its parent is the root, which matches nothing.
    _refuse_dir_at_root_properties(str(PurePosixPath(path).parent))
    # The Worker's generation-marker name: refused, not dropped, so the operator learns
    # why the archive did not import.
    _refuse_reserved_root_name(path)
    # The path rule the publish writes the member under: a C0 or DEL character passes
    # every check above, and would otherwise fail the write after the row had committed.
    try:
        file_store.validate_rel_path(path)
    except InvalidFilePathError as exc:
        raise UnnamableImportMemberError(path) from exc
    # A name of no component but ``.`` names the root, which is no file: the write would
    # refuse it after the row had committed.
    if not PurePosixPath(path).parts:
        raise UnnamableImportMemberError(path)
    # The member-name rule, not the characters a files-API door refuses: the platform's
    # own export of names a running server created must import again.
    _refuse_unstorable(path, is_dir=False)


def refuse_file_and_directory(paths: Iterable[str]) -> None:
    """Refuse a path below another of ``paths``.

    ``paths`` are the normalized paths a publish writes a file at, and a path
    is a file or a directory, never both. :class:`UnnamableImportMemberError`
    names the path below.
    """

    # Each path ending in ``/``, so that only a path below it starts with it.
    written = {f"{path}/" for path in paths}
    # Sorted, a path with any below it is followed by one of those.
    for path, following in pairwise(sorted(written)):
        if following.startswith(path):
            raise UnnamableImportMemberError(following)


def _validate_import_archive(
    file_store: FileStore,
    content: BinaryIO,
    *,
    placement: _Placement,
    max_bytes: int,
    max_entries: int,
    jar_dir: str | None = None,
    max_jar_bytes: int = MAX_PLUGIN_BYTES,
) -> None:
    """Dry-run the import archive, refusing every member before the row commits.

    Drains the SAME hardened generator the write pass runs over (``_archive_entries``:
    zip-slip, symlink / special member, cumulative size, entry count) and discards the
    bytes, so a hostile archive is rejected while there is still no server row to leave
    behind. Those checks read each member's name as the archive gives it, and every
    member is held to them, the ones the import leaves out too.

    Every other check judges the path the member is written at (``placement``,
    :meth:`_Placement.destination`), which is the archive's name only when the archive's
    root is the server's: an import reads the server from a single top-level directory,
    or writes a world under ``world/``, too. A member the import leaves out is not
    judged by them.

    The first is the root ``server.properties`` path: the import write loop persists
    each member at its path, creating its missing parents, so a member written at
    ``server.properties/x`` stands a DIRECTORY where the platform publishes a file,
    which the platform-managed-KEY guard cannot see because a directory carries no keys.
    Only the ROOT name is refused, and a member under a nested
    ``backups/server.properties/`` directory stays ordinary user data.

    Each member's name is judged as the write will judge it, too: the path rule
    (``file_store.validate_rel_path``), whose refusal is
    :class:`UnnamableImportMemberError`, then the member-name rule. ``file_store`` is
    only asked that pure check, so this still runs on the archive pool. The path rule
    admits the working-set root, which a listing names, and the write refuses it, so a
    member that names the root, ``.`` say, is :class:`UnnamableImportMemberError` too.

    So is a member below a path another member is the file at, ``a/b`` beside ``a``: a
    path is a file or a directory, never both. Only what the publish writes is compared,
    by the path it writes: the metadata member and the directory headers are left out,
    as the publish skips them.

    A root ``server.properties`` over :data:`MAX_EDIT_BYTES` (4 MiB) is
    :class:`FileTooLargeError`. The publish reads that member whole and parses it to
    re-apply the platform's keys, in about 32 bytes of memory for each byte of it as
    measured; the Worker reads no larger one, and the files API writes none. So is a
    ``.jar`` or ``.jar.disabled`` directly in ``jar_dir`` over ``max_jar_bytes``, the
    plugin upload's 512 MiB: an import of an archive with no descriptor gives each such
    jar a row from the jar's own bytes, read whole.
    """

    written: list[str] = []
    for entry_path, size in _archive_entries(
        EXPORT_METADATA_FILENAME + ".zip",  # route to the zip branch
        content,
        max_bytes=max_bytes,
        max_entries=max_entries,
    ):
        path = placement.destination(entry_path)
        if path is None:
            continue
        refuse_unpublishable_path(file_store, path)
        if path == _PROPERTIES_FILENAME and size > MAX_EDIT_BYTES:
            raise FileTooLargeError(str(size))
        if size > max_jar_bytes and _is_content_jar(jar_dir, path):
            raise FileTooLargeError(str(size))
        if path != EXPORT_METADATA_FILENAME:
            written.append(path)
    refuse_file_and_directory(written)
    # ``_archive_entries`` skips directory headers, so a directory-only member at the
    # marker's name never reaches the loop above; refuse it the same way. A fault
    # reading the spool is the OSError it was: ``zipfile`` takes one for a file that is
    # no zip.
    with file_faults_kept_apart(content) as archive, zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            if info.is_dir():
                path = placement.destination(info.filename)
                if path is not None:
                    _refuse_reserved_root_name(path)


def _is_content_jar(content_dir: str | None, path: str) -> bool:
    """Whether ``path`` is a jar the plugin reconcile reads, one directly in
    ``content_dir`` (``None`` for a server type with none)."""

    directory, _, name = path.partition("/")
    return (
        content_dir is not None
        and directory == content_dir
        and "/" not in name
        and name.lower().endswith((".jar", ".jar.disabled"))
    )


def _refuse_a_costly_directory(content: BinaryIO, *, max_entries: int) -> None:
    """Refuse a zip directory larger than ``max_entries`` members'.

    The import opens its archive four times, and the archive may be as large as
    :data:`MAX_IMPORT_UPLOAD_BYTES`. So its directory is judged first
    (:func:`has_a_costly_directory`), and a costly one is :class:`FileTooLargeError`,
    the answer more members than the cap get. A body that is no zip is left to the
    metadata read, which refuses it.
    """

    with file_faults_kept_apart(content) as archive:
        if not zipfile.is_zipfile(archive):
            return
        if has_a_costly_directory(archive, max_entries):
            raise FileTooLargeError(str(directory_bytes(archive)))


async def _load(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> Server:
    server = await uow.servers.get_by_id(server_id)
    if server is None or server.community_id != community_id:
        raise ServerNotFoundError(str(server_id.value))
    return server


async def _refuse_past_the_import_caps(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    extra: Sequence[ExportEntry],
    max_entries: int,
    max_decompressed_bytes: int,
) -> None:
    """Refuse an export whose archive its import would refuse.

    The import reads at most ``max_entries`` members, decompressing to at most
    ``max_decompressed_bytes``, and each of ``extra``, the client-only mods' jars and
    the descriptor, is a member too. One past either is
    :class:`ExportTooManyFilesError` or :class:`ExportTooLargeError`, whichever
    cap the count passed: it stops there (:meth:`FileStore.tally_export`).
    """

    tally = await file_store.tally_export(
        community_id=community_id,
        server_id=server_id,
        rel_path=".",
        extra=extra,
        max_members=max_entries,
        max_bytes=max_decompressed_bytes,
    )
    if tally.members > max_entries:
        raise ExportTooManyFilesError(str(server_id.value))
    if tally.size > max_decompressed_bytes:
        raise ExportTooLargeError(str(server_id.value))


def _client_jar_member(rel_path: str) -> str:
    """The archive member that holds the jar of the client-only mod ``rel_path``."""

    return f"{_CLIENT_JARS_DIR}/{PurePosixPath(rel_path).name}"


async def _client_only_jars(
    cache: PluginCacheStore | None, plugins: list[ServerPlugin], server_id: ServerId
) -> tuple[list[ExportEntry], list[ServerPlugin]]:
    """The members an export carries its client-only mods' jars in, and the mods whose
    jar the plugin cache does not hold.

    The working set holds no file for such a mod, so the zip of it has no jar for the
    row. A cache outage is the export's :class:`ServerFileStorageUnavailableError`.
    """

    client_only = [
        (plugin, plugin.sha256)
        for plugin in plugins
        if plugin.side == "client" and plugin.sha256 is not None
    ]
    if cache is None or not client_only:
        return [], []
    try:
        sizes = {entry.sha256: entry.size_bytes for entry in await cache.list_entries()}
    except PluginCacheStorageUnavailableError as exc:
        raise ServerFileStorageUnavailableError(str(server_id.value)) from exc
    jars: list[ExportEntry] = [
        (
            _client_jar_member(plugin.rel_path),
            StreamedContent(size=sizes[sha256], open=partial(cache.open, sha256)),
        )
        for plugin, sha256 in client_only
        if sha256 in sizes
    ]
    return jars, [plugin for plugin, sha256 in client_only if sha256 not in sizes]


def export_download_grant_resource(
    community_id: uuid.UUID, server_id: uuid.UUID
) -> str:
    """The opaque resource string a server-export download grant is bound to.

    Binds the community/server pair, so a grant minted for one server's export
    opens neither another server's nor the same server id addressed under another
    community. The prefix separates it from the other download grants: an export
    grant is not redeemable at the files download, nor a backup grant here. The
    identity Port treats this as an opaque string.
    """

    return f"server-export:{community_id}:{server_id}"


async def _read_whole(
    uow: UnitOfWork,
    finish: FinishOwedSteps | None,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    with_schedules: bool,
) -> tuple[Server, list[ServerPlugin], list[Schedule] | None]:
    """The rows of an export, once they match the working set.

    The steps an interrupted restore or plugin change left are run first with
    ``finish``, under the lifecycle lock, as a start runs them, and the rows are read
    again. If another change is under way by then it is :class:`ServerBusyError`. A
    creation that did not end is :class:`ServerCreationIncompleteError`, and a server
    not at rest :class:`ServerFilesUnsettledError`.
    """

    finished = False
    while True:
        async with uow:
            server = await _load(uow, community_id, server_id)
            plugins = await uow.plugins.list_for_server(server_id)
            schedules = (
                await uow.schedules.list_for_server(server_id)
                if with_schedules
                else None
            )
            owed = await unfinished(uow, server)
        if owed is Unfinished.CREATION:
            raise ServerCreationIncompleteError(str(server_id.value))
        if not server.is_quiescent():
            raise server.not_quiescent_error(ServerFilesUnsettledError)
        if owed is None:
            return server, plugins, schedules
        if finished:
            raise ServerBusyError(str(server_id.value))
        await finish_owed_steps(finish, community_id=community_id, server_id=server_id)
        finished = True


@dataclass(frozen=True)
class ResolveServerExport:
    """Pre-flight the export a download grant is about to be minted for.

    Runs the checks :class:`ExportServer` runs before it streams anything, so the
    mint returns the same 404 (unknown / cross-community server) and the same 409s
    (``creation_incomplete``, ``server_unsettled``) the download would. A running
    server is the *common* export failure, not a race: without this the browser
    would save the mint's problem+json under the export's filename instead of
    showing the error.

    Then it builds the descriptor the export would write, so one the import would refuse
    is the download's :class:`ExportMetadataTooLargeError` here too, and a server of
    more schedules than the import re-creates is its
    :class:`ExportTooManySchedulesError`. The export logs the fields its entries give
    up, so this does not. ``with_schedules`` is the export's: the schedules are read,
    counted and written only when it is set.

    Last it counts the members of the archive the export would write and their bytes, so
    one past the import's caps is the download's :class:`ExportTooManyFilesError` or
    :class:`ExportTooLargeError` here too. The count makes the store calls the export's
    zip makes first, pinning the working set and listing it, so a store outage is the
    download's :class:`ServerFileStorageUnavailableError` here too. It lists, and reads
    no file: beginning the zip reads its first member's bytes. The caps are the
    import's, fields so a test can inject small ones.

    The steps an interrupted restore or plugin change left are finished first here too
    (:func:`_read_whole`).
    """

    uow: UnitOfWork
    clock: Clock
    file_store: FileStore
    cache: PluginCacheStore | None = None
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES
    max_entries: int = MAX_ARCHIVE_ENTRIES
    finish: FinishOwedSteps | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        with_schedules: bool = False,
    ) -> None:
        server, plugins, schedules = await _read_whole(
            self.uow,
            self.finish,
            community_id=community_id,
            server_id=server_id,
            with_schedules=with_schedules,
        )
        metadata_bytes, _trims = _export_descriptor(
            server, plugins, schedules, now=self.clock.now()
        )
        jars, _missing = await _client_only_jars(self.cache, plugins, server_id)
        await _refuse_past_the_import_caps(
            self.file_store,
            community_id=community_id,
            server_id=server_id,
            extra=[*jars, (EXPORT_METADATA_FILENAME, metadata_bytes)],
            max_entries=self.max_entries,
            max_decompressed_bytes=self.max_decompressed_bytes,
        )


@dataclass(frozen=True)
class ServerExport:
    """A started export: the zip byte stream plus the name to save it under.

    The edge needs the server's name for the ``Content-Disposition`` filename, and the
    use case has already loaded the row to build the metadata descriptor -- so it hands
    the name back rather than making the edge re-read it.
    """

    server_name: str
    stream: AsyncIterator[bytes]


@dataclass(frozen=True)
class ExportServer:
    """Stream a whole server as a ZIP (working set + metadata) at rest (file:read).

    At rest only (REQUIREMENTS.md Section 6.9): a running server is
    :class:`ServerFilesUnsettledError` (the edge returns 409), matching the
    directory-download posture -- the authoritative copy is the export source and is
    only well-defined at rest. The zip is the working-set root (built incrementally),
    the jars of client-only mods from the plugin cache (:func:`_client_only_jars`), a
    ``WARNING`` for each it does not hold, and a single ``export_metadata.json``
    descriptor whose ``exported_at`` is read from the :class:`Clock` seam. The
    descriptor carries the row's ``config``, less the keys
    only a start writes (``SYSTEM_JAR_CONFIG_FIELDS``), its ``backup_retention``, and,
    when ``with_schedules`` is set, its schedules. The caller sets it only for an
    exporter who may read them, who holds ``schedule:read`` on the server: they carry
    console commands and warning text, and the ``file:read`` an export needs does not
    imply it. Unset, the descriptor has no ``schedules``, and the import creates none.

    A server whose create seed or import did not finish is
    :class:`ServerCreationIncompleteError`: its working set is only what was written,
    and its archive would import as a whole server that can start. The flag is only ever
    cleared, so a read without the lifecycle lock is enough. The steps an interrupted
    restore or plugin change left are finished first (:func:`_read_whole`), as the
    archive would pair the old plugin rows with the new files, and nothing would ever
    repair the imported copy.

    A descriptor past the ``_MAX_METADATA_BYTES`` the import reads gives up fields of
    its largest plugin entries, a warning for each, until it fits
    (:func:`_fitted_plugin_entries`). One that does not fit once they have none left to
    give up is :class:`ExportMetadataTooLargeError`, raised before the stream exists, so
    no byte of the archive is sent. With ``with_schedules`` set, a server of more than
    ``_MAX_SCHEDULE_ENTRIES`` schedules, which the import would refuse, is
    :class:`ExportTooManySchedulesError` the same way.

    So is an archive past the import's caps: more than ``max_entries`` members, the
    descriptor among them, is :class:`ExportTooManyFilesError`, and members that
    decompress to more than ``max_decompressed_bytes`` are :class:`ExportTooLargeError`
    (:func:`_refuse_past_the_import_caps`). The caps are the import's, fields so a test
    can inject small ones. Its count makes the zip's first store calls, so a store
    outage, or a requested root that does not list, raises from this call too, before
    the stream exists.
    """

    uow: UnitOfWork
    clock: Clock
    file_store: FileStore
    cache: PluginCacheStore | None = None
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES
    max_entries: int = MAX_ARCHIVE_ENTRIES
    finish: FinishOwedSteps | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        with_schedules: bool = False,
    ) -> ServerExport:
        server, plugins, schedules = await _read_whole(
            self.uow,
            self.finish,
            community_id=community_id,
            server_id=server_id,
            with_schedules=with_schedules,
        )

        metadata_bytes, trims = _export_descriptor(
            server, plugins, schedules, now=self.clock.now()
        )
        jars, missing = await _client_only_jars(self.cache, plugins, server_id)
        extra: list[ExportEntry] = [*jars, (EXPORT_METADATA_FILENAME, metadata_bytes)]
        await _refuse_past_the_import_caps(
            self.file_store,
            community_id=community_id,
            server_id=server_id,
            extra=extra,
            max_entries=self.max_entries,
            max_decompressed_bytes=self.max_decompressed_bytes,
        )
        for plugin, trim in trims:
            _logger.warning(
                "the export of server %s leaves out the %s of plugin row %s to fit "
                "its descriptor in %d bytes",
                server_id.value,
                ", ".join(trim),
                plugin.id.value,
                _MAX_METADATA_BYTES,
            )
        for plugin in missing:
            _logger.warning(
                "the export of server %s leaves out the jar of client-only plugin row "
                "%s, which the plugin cache does not hold",
                server_id.value,
                plugin.id.value,
            )
        return ServerExport(
            server_name=server.name.value,
            stream=self.file_store.export_dir(
                community_id=community_id,
                server_id=server_id,
                rel_path=".",
                extra=extra,
            ),
        )


@dataclass(frozen=True)
class ImportServer:
    """Create a fresh server from a ZIP and publish its working set.

    Parses the archive's ``export_metadata.json`` (rejecting a wrong/missing format
    version or a malformed descriptor as :class:`InvalidExportMetadataError` -> 422, and
    a body or member the zip reader cannot read as :class:`UnreadableArchiveError` ->
    422), then composes the existing :class:`CreateServer` use case so the SAME
    validation (server_type/version, edition, name uniqueness) and port auto-assign
    apply -- ``accept_eula`` is left false (the imported working set carries its own
    eula.txt if any).

    The descriptor's ``config`` and ``backup_retention``, both optional, become the new
    row's. A ``config`` that is no object within the config bounds, or that carries a
    NUL or a lone surrogate (:func:`_checked_config`), and a ``backup_retention`` that
    is no policy (:func:`_checked_retention`), are :class:`InvalidExportMetadataError`,
    before the row. A config value this deployment refuses, and a retention with a count
    past the bound a policy write holds, are dropped with a ``WARNING`` instead, so the
    default applies: the archive may come from a deployment that takes them. The keys
    only a start writes are stripped, as a create strips them, so a descriptor cannot
    pin a pooled JAR.

    The descriptor's ``schedules``, optional too, become the new server's, each created
    disabled, so the copy runs nothing on the source's timetable until someone enables
    it. Each entry is held to every rule a schedule create holds its request to
    (:func:`new_schedule`), the cron expression checked by ``calculator``, and no two
    may share a name; more than ``_MAX_SCHEDULE_ENTRIES`` entries, or one that fails, is
    :class:`InvalidExportMetadataError`, before the row. Only the fields of a create's
    request are read: an entry's ``enabled``, and any id, author or run time it carries,
    are not. The rows are added in the transaction that adds the server's, so a failure
    leaves neither.

    The import reads the server from R: the archive's single top-level directory when
    its root holds no file and exactly one directory other than ``__MACOSX``, and else
    its root. Members outside R are left out, the descriptor is looked for at R, and
    every member below R is written at its path relative to R (:class:`_Placement`). An
    archive with no descriptor at R is one this system did not export: ``server_type``
    and ``mc_version`` name what it is, and are refused with a descriptor present, each
    answer an :class:`ImportSourceError` before the row. R is a server folder when it
    holds ``server.properties``, and else a world, written under ``world/``, when it
    holds ``level.dat``; it is ``unrecognized_archive_layout`` otherwise. The root
    ``__MACOSX/`` is left out of such an archive. A field the request leaves out is
    detected (:mod:`.import_detection`): the type from the names below R, before the dry
    run, and the version from the world's ``level.dat`` among the spilled members, after
    it, each on the archive-validation pool. What is not detected is
    ``missing_server_type`` or ``missing_mc_version``. Its rows come from the jars
    directly in the type's content directory, through the backup restore's reconcile
    (``_reconcile_plugins``), which reads each whole, so one over ``max_jar_bytes`` is
    :class:`FileTooLargeError` in the dry run. A reconcile that cannot finish is
    :class:`WorkingSetSeedFailedError`, the working set whole.

    The whole archive is then validated in a dry-run pass
    (:func:`_validate_import_archive`: the hardened ``_archive_entries`` checks —
    zip-slip, size, and entry-count caps — plus the root ``server.properties`` path,
    each member's name under the path rule and the member-name rule, and no path both a
    file and a directory) BEFORE the row is created, so a hostile archive 413/422s with
    no server row left behind. A member whose name carries a C0 control character or
    DEL, which no write can name, is :class:`UnnamableImportMemberError`, and so is a
    member below a path another member is the file at. A member named
    ``server.properties/…`` is 422 ``platform_managed_path``, the same answer the
    files-API doors give: the publish creates the member's parents, so it would stand a
    DIRECTORY where the platform publishes a file. Only the ROOT name is guarded — a
    nested ``backups/server.properties/…`` member is ordinary user data. Only after both
    the metadata and the entries validate does the row commit; the write pass then
    publishes the entries as the initial working set, with the metadata member itself
    excluded. The name comes from the caller, not the metadata, and is checked before
    the archive is read.

    Each exported plugin entry is checked before the row is created too
    (:meth:`_checked_plugin`). An entry that fails is
    :class:`InvalidExportMetadataError`.

    Each read of the archive (the metadata, the dry run and the read of the entries to
    publish) runs on the archive-validation pool it shares with the other upload doors
    (:mod:`.archive_validation`), and so does the check of the plugin entries, so a
    crafted import can hold a thread of that pool but none of the default executor's. It
    still holds the event loop at times, as that thread keeps the GIL through the
    descriptor's parse and through a garbage collection: a crafted one-row 2 MiB
    descriptor was measured to hold it for up to about 250 ms.

    ``content`` is the request's spooled upload, which the request owns. Each read takes
    it where it lies, and the read of the entries to publish decompresses them into an
    :class:`~.files.ArchiveSpill`, from which the publish writes each one. So what an
    import holds in memory does not grow with its size, but for the archive's root
    ``server.properties``, read whole to re-apply the platform's keys, and the
    content-directory jars the reconcile reads. The dry run refuses a
    ``server.properties`` over :data:`MAX_EDIT_BYTES`, and the publish reads and parses
    it on a thread: on the event loop, one of 4 MiB was measured to hold every other
    request for about 1.3 s. A spill that fills the temporary directory (``ENOSPC``, or
    ``EDQUOT`` for a quota) is :class:`InsufficientStorageError`, before the row, with a
    ``WARNING`` naming the errno and the directory.

    On publish, the imported ``server.properties`` has every platform-managed key
    re-applied via :func:`apply_platform_properties`: the archive carries the SOURCE
    server's values and nothing downstream re-applies this server's, so the file would
    otherwise disagree with the DB from the moment of import onward. That means the
    create-assigned ``server-port``, the RCON keys (``enable-rcon=true`` and
    ``rcon.port`` are always overwritten, but ``rcon.password`` is set only when the
    archive's value is missing/empty; the server's next start writes a fresh one), and
    the resource-pack keys, which are cleared: the freshly created server carries no
    assignment, so the source deployment's pack URL is not its to serve. The keys can
    grow the file, here and at the server's first start, and one they would take past 4
    MiB, the most the Worker reads, is :class:`FileTooLargeError` before the row is
    created (:func:`_refuse_oversized_properties`). If the archive has no
    ``server.properties`` at all, the composed :class:`CreateServer` already seeded one
    with the same platform keys and the overrides of the descriptor's ``config``, and
    only those: it is asked for no new-server defaults, so an imported server does not
    gain the ``sync-chunk-writes=false`` a created one starts with.

    The publish and the plugin rows run inside the lifecycle-lock hold the composed
    :class:`CreateServer` takes before the row commits, so a start racing the import
    waits for the whole working set, or is refused ``server_busy``, instead of hydrating
    it half-written. The archive's entries are read before that hold, so the lock is not
    held while the read waits for the archive-validation pool. The creation ends once
    the plugin rows are in: an import that fails, is cancelled or dies before that
    leaves a server that cannot start.

    The archive may decompress to :data:`MAX_DECOMPRESSED_BYTES` (8 GiB), the size a
    backup is held to, in at most :data:`MAX_ARCHIVE_ENTRIES` (10,000) members,
    directories included; the files upload's extract keeps its 512 MiB. The upload may
    be as large as the export of a working set at both caps (:attr:`max_upload_bytes`),
    and a zip directory larger than that many members' is refused before the archive is
    opened (:func:`_refuse_a_costly_directory`). All three are
    :class:`FileTooLargeError`. The two caps are fields (not bare constants) so a test
    can inject tiny caps and trip the guards with a small archive, and the upload cap
    follows from them by the rule the defaults follow; production wiring uses the
    defaults.

    Import is a Bedrock enablement path like the two install paths: re-creating the
    exported plugin set runs the SAME Geyser detection and allocation as
    :class:`InstallPlugin` / :class:`InstallFromCatalog` (``bedrock_port_range`` is the
    deployment's assignable Bedrock UDP window, or ``None`` when the gate is off -- no
    allocation, import still succeeds).
    """

    create_server: CreateServer
    file_store: FileStore
    calculator: NextRunCalculator
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES
    max_entries: int = MAX_ARCHIVE_ENTRIES
    bedrock_port_range: PortRange | None = None
    cache: PluginCacheStore | None = None
    max_jar_bytes: int = MAX_PLUGIN_BYTES
    # Reads the imported rows' manifest facts again: an older parser can have read
    # those the archive carries.
    facts: PluginFactsRefresh | None = None

    @property
    def max_upload_bytes(self) -> int:
        """The largest archive this import reads: what its caps let the export
        write (:func:`_import_upload_bytes`)."""

        return _import_upload_bytes(self.max_decompressed_bytes, self.max_entries)

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        name: str,
        content: BinaryIO,
        server_type: str | None = None,
        mc_version: str | None = None,
    ) -> Server:
        # The name is refused before the archive is read, as an update refuses it first.
        ServerName(name)
        size = size_of(content)
        if size > self.max_upload_bytes:
            raise FileTooLargeError(str(size))

        # Every read of the archive runs on the archive-validation pool: on the event
        # loop it would stall every other request, and on the default executor a few
        # such imports would starve everything else that runs there. Opening the zip
        # parses its whole directory, so the directory's size and records are judged
        # before it is opened.
        await run_archive_validation(
            _refuse_a_costly_directory, content, max_entries=self.max_entries
        )
        archive = await run_archive_validation(
            _parse_metadata,
            content,
            fields_given=server_type is not None or mc_version is not None,
            detect_type=server_type is None,
        )
        if archive.metadata is not None:
            metadata = archive.metadata
            placement = _Placement(top=archive.top)
            jar_dir = None
        else:
            metadata, placement = _foreign_import(
                archive, server_type=server_type, mc_version=mc_version
            )
            jar_dir = _content_dir_of(metadata.server_type)
        # The plugin entries are checked there too: a descriptor at its caps was
        # measured to take about 200 ms to check.
        plugin_dicts = await run_archive_validation(self._checked_plugins, metadata)
        # So are the schedule entries, each cron expression searched once. Their ids are
        # minted here, on the loop: ``uuid4`` gives up the GIL to read the OS's
        # randomness, and a thread that gives it up and takes it back each entry keeps
        # the loop from taking it in between: a crafted descriptor of 1,000 slow crons
        # was measured to hold the loop up to 708 ms that way.
        schedule_ids = [ScheduleId.new() for _ in metadata.schedules]
        schedules = await run_archive_validation(
            self._checked_schedules,
            metadata,
            schedule_ids,
            now=self.create_server.clock.now(),
        )
        # Validate the whole archive (zip-slip / size / entry-count, and the root
        # server.properties path) BEFORE the row is created, so a hostile archive
        # 413/422s with no server row left behind. The metadata member is included in
        # this pass (it is a normal archive entry); only its write is skipped later. A
        # crafted archive that passes this pass costs as much again in the read of the
        # entries to publish, below.
        await run_archive_validation(
            _validate_import_archive,
            self.file_store,
            content,
            placement=placement,
            max_bytes=self.max_decompressed_bytes,
            max_entries=self.max_entries,
            jar_dir=jar_dir,
            max_jar_bytes=self.max_jar_bytes,
        )
        with ArchiveSpill() as spill:
            return await self._create_from(
                community_id=community_id,
                name=name,
                content=content,
                spill=spill,
                placement=placement,
                metadata=metadata,
                plugin_dicts=plugin_dicts,
                schedules=schedules,
                foreign=archive.metadata is None,
            )

    async def _create_from(
        self,
        *,
        community_id: CommunityId,
        name: str,
        content: BinaryIO,
        spill: ArchiveSpill,
        placement: _Placement,
        metadata: _Metadata,
        plugin_dicts: list[dict[str, object]],
        schedules: list[Schedule],
        foreign: bool,
    ) -> Server:
        # Spill the entries the publish writes, on the same pool and before the row's
        # lifecycle lock is taken, so the lock is not held while this waits for a thread
        # of that pool. The same call maps each to the path it is written at. A spill
        # that fills the temporary directory is an operator's to clear, before the row.
        with refuse_full_temp_dir("server import", "spilling the archive's members"):
            writes = await run_archive_validation(
                _spill_writes,
                spill,
                content,
                placement=placement,
                max_bytes=self.max_decompressed_bytes,
                max_entries=self.max_entries,
            )
        # The platform keys must not take the server.properties past 4 MiB, judged
        # before the row with the password it gets.
        rcon_password = self.create_server.token_generator()
        await run_archive_validation(
            _refuse_oversized_properties,
            spill,
            writes,
            port_range=self.create_server.port_range,
            rcon_password=rcon_password,
        )
        # An archive with no descriptor sent with no version: the version its world was
        # saved by, read from the spill on the same pool. It then passes the create's
        # validator as a given one does.
        mc_version = metadata.mc_version
        if mc_version is None:
            mc_version = await run_archive_validation(
                detected_mc_version, spill, writes
            )
            if mc_version is None:
                raise ImportSourceError("missing_mc_version")

        # A client-only mod's jar goes to the plugin cache, not into the working set.
        jars = dict(writes)
        client_jars = {
            _client_jar_member(str(raw["rel_path"]))
            for raw in plugin_dicts
            if raw.get("side") == "client"
        }
        writes = [(path, member) for path, member in writes if path not in client_jars]

        async def populate(server: Server, lock: HeldLifecycleLock) -> None:
            await self._publish_working_set(
                community_id=community_id,
                server_id=server.id,
                game_port=server.game_port,
                spill=spill,
                writes=writes,
                rcon_password=rcon_password,
                lock=lock,
            )

        async def add_rows(server: Server, lock: HeldLifecycleLock) -> Server:
            if foreign:
                return await self._reconcile_plugin_rows(
                    community_id=community_id, server=server, lock=lock
                )
            return await self._import_plugins(
                server=server,
                plugin_dicts=plugin_dicts,
                spill=spill,
                jars=jars,
                now=self.create_server.clock.now(),
                lock=lock,
            )

        # Create the row through the shared use case: it runs the version validator
        # (unknown-version -> 422), assigns the game port, and enforces name uniqueness
        # (409). accept_eula stays false on purpose. The publish runs inside its
        # lifecycle-lock hold, and the creation ends after the plugin rows.
        # The source's config and backup retention carry over, and a config value this
        # deployment refuses is dropped, not refused; its schedules are added with the
        # row.
        server = await self.create_server(
            community_id=community_id,
            name=name,
            mc_edition=metadata.mc_edition,
            mc_version=mc_version,
            server_type=metadata.server_type,
            config=metadata.config,
            backup_retention=metadata.backup_retention,
            drop_refused_config=True,
            schedules=schedules,
            accept_eula=False,
            new_server_defaults=False,
            populate=populate,
            add_plugin_rows=add_rows,
        )
        if self.facts is not None:
            self.facts.start(server.id)
        return server

    def _checked_plugins(self, metadata: _Metadata) -> list[dict[str, object]]:
        """The exported plugin entries, each checked by :meth:`_checked_plugin`.

        Every entry's ``rel_path`` names a file in the content directory of the
        metadata's server type, so a server type with none, vanilla, carries no entry
        (:class:`InvalidExportMetadataError`), and one the platform does not know is the
        :class:`UnknownServerTypeError` the create would raise. Two entries with one
        ``rel_path`` are refused too: the second row would break ``UNIQUE(server_id,
        rel_path)`` after the server row had committed.
        """

        if not metadata.plugins:
            return []
        try:
            server_type = ServerType(metadata.server_type)
        except ValueError as exc:
            raise UnknownServerTypeError(metadata.server_type) from exc
        try:
            content_dir = content_dir_for_server_type(server_type)
        except UnsupportedPluginServerTypeError as exc:
            raise InvalidExportMetadataError(
                "plugin entries on a server type without plugins"
            ) from exc
        checked = [
            self._checked_plugin(raw, content_dir=content_dir)
            for raw in metadata.plugins
        ]
        rel_paths = {entry["rel_path"] for entry in checked}
        if len(rel_paths) != len(checked):
            raise InvalidExportMetadataError("two plugin entries share a rel_path")
        return checked

    def _checked_schedules(
        self,
        metadata: _Metadata,
        schedule_ids: Sequence[ScheduleId],
        *,
        now: dt.datetime,
    ) -> list[Schedule]:
        """The descriptor's schedule entries, each checked by
        :meth:`_checked_schedule` at ``now``, built disabled, and given the id
        of ``schedule_ids`` at its index.

        Two entries of one name are refused too: the second row would break
        ``UNIQUE(server_id, name)`` at the commit that adds the server row.
        """

        checked = [
            self._checked_schedule(raw, schedule_id, now=now)
            for raw, schedule_id in zip(metadata.schedules, schedule_ids, strict=True)
        ]
        if len({schedule.name for schedule in checked}) != len(checked):
            raise InvalidExportMetadataError("two schedule entries share a name")
        return checked

    def _checked_schedule(
        self, raw: object, schedule_id: ScheduleId, *, now: dt.datetime
    ) -> Schedule:
        """A schedule entry of the descriptor, as a disabled schedule.

        Its fields are those of a schedule create's request, so each must hold the type
        that request's schema reads: ``name`` and ``timezone`` strings, the latter
        ``UTC`` when absent; ``action`` one of :class:`ScheduleAction`'s values;
        ``cron`` and ``command`` strings or ``null``; ``interval_seconds`` an integer or
        ``null``; ``warning_steps`` ``null`` or a list of objects of an integer
        ``offset_minutes`` and a string ``message``; ``only_when_running`` a boolean or
        ``null``. No string in them may carry a NUL or a lone surrogate, which no stored
        text can hold. Then :func:`new_schedule` holds them to every rule a create does.
        Any other field, ``enabled`` among them, is not read. Raises
        :class:`InvalidExportMetadataError` for an entry that fails.
        """

        if not isinstance(raw, dict):
            raise InvalidExportMetadataError("schedule entry is not an object")
        name = raw.get("name")
        action = raw.get("action")
        cron = raw.get("cron")
        interval_seconds = raw.get("interval_seconds")
        timezone = raw.get("timezone", DEFAULT_TIMEZONE)
        command = raw.get("command")
        steps = raw.get("warning_steps")
        only_when_running = raw.get("only_when_running")
        if not (
            isinstance(name, str)
            and isinstance(timezone, str)
            and isinstance(cron, str | None)
            and isinstance(command, str | None)
        ):
            raise InvalidExportMetadataError("schedule field is not a string")
        if interval_seconds is not None and (
            not isinstance(interval_seconds, int) or isinstance(interval_seconds, bool)
        ):
            raise InvalidExportMetadataError("schedule interval is not an integer")
        if not isinstance(only_when_running, bool | None):
            raise InvalidExportMetadataError("schedule only_when_running is not a bool")
        if action not in tuple(member.value for member in ScheduleAction):
            raise InvalidExportMetadataError("schedule action is not allowed")
        if steps is not None and not (
            isinstance(steps, list)
            and all(
                isinstance(step, dict)
                and isinstance(step.get("offset_minutes"), int)
                and not isinstance(step.get("offset_minutes"), bool)
                and isinstance(step.get("message"), str)
                for step in steps
            )
        ):
            raise InvalidExportMetadataError(
                "schedule warning_steps has the wrong shape"
            )
        warning_steps = (
            None
            if steps is None
            else [(step["offset_minutes"], step["message"]) for step in steps]
        )
        messages = [message for _, message in warning_steps or ()]
        if not _storable([name, timezone, cron, command, *messages]):
            raise InvalidExportMetadataError(
                "schedule entry carries a NUL or a lone surrogate"
            )
        try:
            return new_schedule(
                schedule_id=schedule_id,
                server_id=_NO_SERVER_YET,
                name=name,
                action=ScheduleAction(action),
                cron=cron,
                interval_seconds=interval_seconds,
                timezone=timezone,
                enabled=False,
                command=command,
                warning_steps=warning_steps,
                only_when_running=only_when_running,
                created_by=None,
                now=now,
                calculator=self.calculator,
            )
        except InvalidScheduleError as exc:
            raise InvalidExportMetadataError(f"schedule: {exc}") from exc

    def _checked_plugin(self, raw: object, *, content_dir: str) -> dict[str, object]:
        """An exported plugin entry, checked before the row is created.

        The entry is the archive's, so its ``filename`` gets the catalog's treatment:
        the basename, with each character the upload rule refuses replaced, which must
        then pass the plugin rule. Its ``rel_path`` names the archive member the
        plugin's file is, so it is kept as it is, and only checked: it must be
        ``<content_dir>/<name>``, as every plugin row's is, since a remove or a toggle
        deletes or renames the path the row names, and it must be a safe relative path.
        Its name must end in ``.jar`` or ``.jar.disabled``, in any case, the name the
        Files API leaves to the Plugin API alone. A disable renames it to
        ``<name>.disabled``, so its name is held to the plugin rule's length too, less
        the suffix a disabled plugin's already carries, but not to the rule's
        characters: a restored jar's row keeps the name its file has on disk. Its
        display name is made to fit the display-name rule, as a catalog title is, an
        explicit ``null`` taken as a missing one.

        The ``rel_path`` and each other field are stored as they are (only the
        manifest's fields are held to the caps an ingest holds a jar's to), after the
        row is created, so they are checked here, before: ``loader_type``, ``source``
        and ``side`` must hold one of their values when present, each text field must be
        a string or ``null``, and no string in them, at any depth and keys included, may
        carry a NUL or a lone surrogate, which no stored text can hold. Nor may a JSON
        field carry a NaN or an infinity, at any depth; ``size_bytes`` must be ``null``
        or an integer its column holds; and ``sha256`` and ``checksum_sha512`` must fit
        the column and the index they are stored in. A catalog project id, the
        ``source_project_id`` or a ``project_id`` in ``catalog_dependencies`` or
        ``dependencies``, goes into a catalog URL, so it must be at most
        :data:`MAX_PROJECT_ID_CHARS` characters, as a catalog request's must. No field
        may nest deeper than :data:`_MAX_PLUGIN_FIELD_DEPTH` levels. Each JSON field,
        when present, must be a list of what the plugin validation reads in it, as
        :data:`_PLUGIN_LIST_FIELDS` says, and ``provided_versions`` an object whose
        values are lists of strings, the versions the validation compares. Raises
        :class:`InvalidExportMetadataError` for an entry that fails any of these.
        """

        if not isinstance(raw, dict):
            raise InvalidExportMetadataError("plugin entry is not an object")
        filename = raw.get("filename")
        rel_path = raw.get("rel_path")
        if not isinstance(filename, str) or not isinstance(rel_path, str):
            raise InvalidExportMetadataError("plugin filename or rel_path is missing")
        if not _storable([rel_path, *(raw.get(key) for key in _PLUGIN_STORED_FIELDS)]):
            raise InvalidExportMetadataError(
                "plugin entry carries a NUL, a lone surrogate, a NaN or an infinity"
            )
        if not all(_nests_within(raw.get(key)) for key in _PLUGIN_STORED_FIELDS):
            raise InvalidExportMetadataError("plugin entry nests too deeply")
        try:
            safe = sanitize_plugin_filename(filename)
        except ValueError as exc:
            raise InvalidExportMetadataError("plugin filename is not allowed") from exc
        if not is_valid_plugin_filename(safe):
            raise InvalidExportMetadataError("plugin filename is not allowed")
        directory, _, name = rel_path.partition("/")
        if (
            directory != content_dir
            or "/" in name
            or not name.lower().endswith((".jar", ".jar.disabled"))
        ):
            raise InvalidExportMetadataError("plugin rel_path is not allowed")
        clean_name = strip_disabled_suffix(name)
        if len(clean_name.encode("utf-8")) > MAX_PLUGIN_FILENAME_BYTES:
            raise InvalidExportMetadataError("plugin rel_path is not allowed")
        try:
            self.file_store.validate_rel_path(rel_path)
        except InvalidFilePathError as exc:
            raise InvalidExportMetadataError("plugin rel_path is not allowed") from exc
        for key, values in _PLUGIN_ENUM_FIELDS.items():
            if key in raw and raw[key] not in values:
                raise InvalidExportMetadataError(f"plugin {key} is not allowed")
        for key in ("display_name", *_PLUGIN_TEXT_FIELDS):
            if not isinstance(raw.get(key), str | None):
                raise InvalidExportMetadataError(f"plugin {key} is not a string")
        for key, item_type in _PLUGIN_LIST_FIELDS.items():
            items = raw.get(key, [])
            if not isinstance(items, list) or not all(
                isinstance(item, item_type) for item in items
            ):
                raise InvalidExportMetadataError(f"plugin {key} has the wrong shape")
        aliases = raw.get("aliases")
        if aliases is not None and not (
            isinstance(aliases, dict)
            and all(
                isinstance(ids, list) and all(isinstance(pid, str) for pid in ids)
                for ids in aliases.values()
            )
        ):
            raise InvalidExportMetadataError("plugin aliases has the wrong shape")
        sides = raw.get("mod_sides")
        if sides is not None and not (
            isinstance(sides, dict)
            and all(side in get_args(PluginSide) for side in sides.values())
        ):
            raise InvalidExportMetadataError("plugin mod_sides has the wrong shape")
        versions = raw.get("provided_versions", {})
        if not isinstance(versions, dict) or not all(
            isinstance(copies, list)
            and all(isinstance(version, str) for version in copies)
            for copies in versions.values()
        ):
            raise InvalidExportMetadataError(
                "plugin provided_versions has the wrong shape"
            )
        if len(raw.get("sha256") or "") > _MAX_PLUGIN_SHA256_CHARS:
            raise InvalidExportMetadataError("plugin sha256 is too long")
        checksum = raw.get("checksum_sha512") or ""
        if len(checksum.encode("utf-8")) > _MAX_PLUGIN_SHA512_BYTES:
            raise InvalidExportMetadataError("plugin checksum_sha512 is too long")
        project_ids = [
            raw.get("source_project_id"),
            *(
                dep.get("project_id")
                for key in ("catalog_dependencies", "dependencies")
                for dep in raw.get(key, [])
            ),
        ]
        if any(
            isinstance(project_id, str) and len(project_id) > MAX_PROJECT_ID_CHARS
            for project_id in project_ids
        ):
            raise InvalidExportMetadataError("plugin catalog project id is too long")
        size = raw.get("size_bytes")
        if size is not None and not (
            isinstance(size, int) and -(2**63) <= size < 2**63
        ):
            raise InvalidExportMetadataError("plugin size_bytes is not allowed")
        try:
            display_name = fitted_display_name(
                raw.get("display_name") or "", filename=safe
            )
        except ValueError as exc:
            raise InvalidExportMetadataError("plugin has no name that shows") from exc
        return {**raw, "filename": safe, "display_name": display_name}

    async def _publish_working_set(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        game_port: int | None,
        spill: ArchiveSpill,
        writes: list[tuple[str, SpilledMember]],
        rcon_password: str,
        lock: HeldLifecycleLock,
    ) -> None:
        """Write the archive members into the new server's first published version.

        Runs only after :meth:`__call__`'s pre-commit validate pass has cleared the
        whole archive, so the members in ``spill`` (the SAME hardened extraction,
        ``_archive_entries``, spilled before the row) are already known-safe, each
        written at the path the validate pass judged, the one ``writes`` pairs it with
        (:func:`_spill_writes`); the metadata member, and each member the import leaves
        out, are not in ``writes``, so they never land in the working set.
        ``rcon_password`` is the one :func:`_refuse_oversized_properties` judged the
        root ``server.properties`` with. A failure (:func:`publish_working_set`) leaves
        the committed row, unstartable, and surfaces as a mapped 503, never an unmapped
        500.
        """

        async def members() -> AsyncIterator[tuple[str, bytes | BinaryIO]]:
            for path, member in writes:
                yield path, spill.open(member)

        await publish_working_set(
            file_store=self.file_store,
            community_id=community_id,
            server_id=server_id,
            game_port=game_port,
            files=members(),
            rcon_password=lambda: rcon_password,
            lock=lock,
        )

    async def _reconcile_plugin_rows(
        self, *, community_id: CommunityId, server: Server, lock: HeldLifecycleLock
    ) -> Server:
        """Give the jars of an archive with no descriptor their plugin rows.

        Such an archive has no ``plugins`` list, and the Files API leaves the jars of
        the content directory to the Plugin API. So the published working set is
        reconciled as a backup restore reconciles it
        (:func:`~.backups._reconcile_plugins`): each ``.jar`` or ``.jar.disabled``
        directly in the content directory gets a row from its own bytes, its manifest
        parsed, and a Geyser among them a Bedrock port from ``bedrock_port_range``.
        Inside the creation's lifecycle lock ``lock``, on the row as re-read under it,
        which is returned, since the port's allocation writes the whole row back.

        A jar that cannot be read, a Bedrock port that cannot be allocated, a lost lock,
        a row a delete removed, and a store outage while a client-only jar is removed
        are each :class:`WorkingSetSeedFailedError`, as for an export's plugin rows
        (:func:`add_plugin_rows`), and the server's creation stays unfinished. With no
        Bedrock port free, it is :class:`CreationWithoutBedrockPortError`.
        """

        uow = self.create_server.uow
        try:
            async with uow:
                fresh = await uow.servers.get_by_id(server.id)
            if fresh is None:
                raise ServerNotFoundError(str(server.id.value))
            await _reconcile_plugins(
                lock,
                uow=uow,
                file_store=self.file_store,
                cache=self.cache,
                clock=self.create_server.clock,
                bedrock_port_range=self.bedrock_port_range,
                community_id=community_id,
                server_id=server.id,
                server=fresh,
            )
        except (
            PluginReconcileIncompleteError,
            PortAlreadyTakenError,
            PortRangeExhaustedError,
            LifecycleLockLostError,
            ServerNotFoundError,
            ServerFileStorageUnavailableError,
        ) as exc:
            _logger.warning(
                "reconciling the plugin rows failed (%s); server row committed but "
                "plugin rows are incomplete (delete it and import it again)",
                type(exc).__name__,
                extra={"server_id": str(server.id.value)},
            )
            raise _plugin_rows_failed(server.id, exc) from exc
        return fresh

    async def _import_plugins(
        self,
        *,
        server: Server,
        plugin_dicts: list[dict[str, object]],
        spill: ArchiveSpill,
        jars: dict[str, SpilledMember],
        now: dt.datetime,
        lock: HeldLifecycleLock,
    ) -> Server:
        """Re-create plugin rows from the exported metadata.

        Import is an enablement path like the two install paths: a Geyser row in the
        exported set runs the SAME detection and allocation as :class:`InstallPlugin` /
        :class:`InstallFromCatalog` (``allocate_bedrock_port_if_geyser``), inside the
        per-server lifecycle lock the creation holds, ``lock``, so a concurrent PATCH
        cannot be clobbered by the whole-entity write-back. The server entity is
        re-fetched under the lock so the allocation operates on the current row, not the
        stale create-time snapshot. By this point the server row and its working set are
        already committed, so a Bedrock window exhaustion -- or the
        ``UNIQUE(bedrock_port)`` backstop firing on a concurrent allocation racer
        (:class:`PortAlreadyTakenError`) -- is a post-commit failure here, not a clean
        abort with no row created. The first is
        :class:`CreationWithoutBedrockPortError` (503 ``bedrock_port_range_exhausted``,
        naming the server), and the second :class:`WorkingSetSeedFailedError` (503
        ``seed_failed``) rather than the install paths' 409 ``bedrock_port_taken``
        (which implies nothing was created yet). A lifecycle lock lost before the plugin
        commit is the same post-commit failure, rather than ``lifecycle_lock_lost``,
        whose retry would only meet the name this import already took. So is a row the
        re-fetch no longer finds: only a delete that took a lost lock removes it, and
        the import's server is then gone.

        Each jar the archive holds for a row, by its path in ``jars``, is hashed and
        stored in the plugin cache first, a client-only mod's from
        :data:`_CLIENT_JARS_DIR`, and the row takes the hashes of that jar. The hashes
        in the archive are never used: a catalog install finds a cached jar by any
        community's row, so a row names no jar this import did not read. A row whose
        jar the archive lacks has no hash. A blob already cached is written
        again, so that the cache's garbage collection does not take it for an old one
        before the rows commit. A jar the cache cannot store leaves its row with no
        ``sha256``, as a restore does. The next restore stores it, but for a
        client-only mod's, which the working set does not hold.
        """

        if not plugin_dicts:
            return server
        plugins = [
            _deserialize_plugin(raw, server_id=server.id, now=now)
            for raw in plugin_dicts
        ]
        for plugin in plugins:
            member = jars.get(plugin.rel_path)
            if plugin.side == "client":
                member = jars.get(_client_jar_member(plugin.rel_path), member)
            if member is None:
                continue
            plugin.checksum_sha512 = await hexdigest_off_loop(
                spill.open(member), "sha512"
            )
            if self.cache is None:
                continue
            try:
                plugin.sha256 = await ingest_into_cache(
                    self.cache, spill.open(member), rewrite=True
                )
            except PluginCacheStorageUnavailableError:
                _logger.warning(
                    "the import could not store %s in the plugin cache; its row "
                    "names no cached jar",
                    plugin.rel_path,
                    extra={"server_id": str(server.id.value)},
                )
        return await add_plugin_rows(
            self.create_server.uow,
            server=server,
            plugins=plugins,
            port_range=self.bedrock_port_range,
            now=now,
            lock=lock,
        )


def _spill_writes(
    spill: ArchiveSpill,
    content: BinaryIO,
    *,
    placement: _Placement,
    max_bytes: int,
    max_entries: int,
) -> list[tuple[str, SpilledMember]]:
    """Spill the members of ``content``, and list the ones the publish writes, each with
    the path ``placement`` gives it.

    Runs on the archive-validation pool, so the event loop maps no name: a member the
    import leaves out is held to no member-name rule, and mapping 10,000 long names was
    measured at about 0.5 s. The descriptor and each member left out are not listed.
    Members of one path are admitted, and the last one wins, as on the files upload's
    extract. Of the root server.properties only that one is listed, as the publish reads
    and parses each copy it is given, about 1.45 s at 4 MiB when measured, and 8 GiB
    holds about 2,000 of them.
    """

    spill.fill(
        EXPORT_METADATA_FILENAME + ".zip",  # route to the zip branch
        content,
        max_bytes=max_bytes,
        max_entries=max_entries,
    )
    placed = [(placement.destination(member.path), member) for member in spill.members]
    last_properties = max(
        (i for i, (path, _) in enumerate(placed) if path == _PROPERTIES_FILENAME),
        default=None,
    )
    return [
        (path, member)
        for i, (path, member) in enumerate(placed)
        if path is not None
        and path != EXPORT_METADATA_FILENAME
        and (path != _PROPERTIES_FILENAME or i == last_properties)
    ]


def _refuse_oversized_properties(
    spill: ArchiveSpill,
    writes: list[tuple[str, SpilledMember]],
    *,
    port_range: PortRange,
    rcon_password: str,
) -> None:
    """Refuse a root ``server.properties`` the platform keys would take past 4 MiB, the
    most the Worker reads and writes at start, as the publish or the server's first
    start writes them.

    The publish re-applies them (:func:`publish_working_set`) once the row has
    committed, so the file ``writes`` publishes is judged here, before the row,
    with the keys it will get: ``rcon_password`` when it has none, no resource
    pack, and for the port the top of ``port_range``. The create assigns the
    port with the row, and only its width counts, so a file is refused early by
    as many bytes as the top port has digits more than the assigned one (at
    most 4; none in a range whose ports have one width). A file that does not
    fit is :class:`FileTooLargeError`, the answer one past 4 MiB gets. It reads
    the file whole, at most 4 MiB, so it runs on the archive pool.
    """

    for path, member in writes:
        if str(PurePosixPath(path)) != _PROPERTIES_FILENAME:
            continue
        if not platform_properties_fit(
            spill.read(member),
            game_port=port_range.end,
            rcon_password=rcon_password,
            resource_pack=None,
        ):
            raise FileTooLargeError(path)


def _foreign_import(
    archive: _Archive, *, server_type: str | None, mc_version: str | None
) -> tuple[_Metadata, _Placement]:
    """What an import of ``archive``, which has no descriptor, creates, and where it
    writes each member.

    R is a server folder when it holds ``server.properties``, written as it is,
    and else a world when it holds ``level.dat``, written under ``world/``. It
    is :class:`ImportSourceError` ``unrecognized_archive_layout`` when it holds
    neither. Either way the root ``__MACOSX/`` is left out. The server type is
    the request's, or else the one detected from the archive's names
    (``archive.server_type``), and the import is :class:`ImportSourceError`
    ``missing_server_type`` with neither. The version is the request's, or
    ``None`` to be detected once the members are spilled. The edition is
    Java's.
    """

    if not archive.has_properties and not archive.has_level_dat:
        raise ImportSourceError("unrecognized_archive_layout")
    if server_type is None:
        if archive.server_type is None:
            raise ImportSourceError("missing_server_type")
        server_type = archive.server_type.value
    metadata = _Metadata(
        mc_edition="java", mc_version=mc_version, server_type=server_type
    )
    placement = _Placement(
        top=archive.top, world=not archive.has_properties, drop_macosx=True
    )
    return metadata, placement


def _content_dir_of(server_type: str) -> str | None:
    """The content directory of ``server_type``, ``None`` for one with none.

    A type the platform does not know is the :class:`UnknownServerTypeError`
    the create would raise.
    """

    try:
        return content_dir_for_server_type(ServerType(server_type))
    except ValueError as exc:
        raise UnknownServerTypeError(server_type) from exc
    except UnsupportedPluginServerTypeError:
        return None


async def publish_working_set(
    *,
    file_store: FileStore,
    community_id: CommunityId,
    server_id: ServerId,
    game_port: int | None,
    files: AsyncIterator[tuple[str, bytes | BinaryIO]],
    rcon_password: Callable[[], str],
    lock: HeldLifecycleLock,
) -> None:
    """Write ``files`` into a new server's first published version, in order.

    Each item of ``files`` is a path relative to the working-set root and the file's
    bytes, checked by :func:`refuse_unpublishable_path` and
    :func:`refuse_file_and_directory` before the server row was created, as
    :meth:`ImportServer._publish_working_set` and the modpack creation check them.
    ``files`` gives the root ``server.properties`` at most once, the copy that wins,
    since each one given is read and parsed. It has the platform's keys re-applied
    first, on a thread. A failure, of a write, of the lock ``lock`` or of reading
    ``files``, is :class:`WorkingSetSeedFailedError`.
    """

    try:
        async for rel_path, content in files:
            data = content
            # The path the store writes the member at, however the archive spells it:
            # ``./server.properties`` is the root file too.
            if str(PurePosixPath(rel_path)) == _PROPERTIES_FILENAME:
                # Re-apply every platform-managed key to the archive's server.properties
                # before it is published: the archive carries the SOURCE server's
                # values, and nothing downstream re-applies this server's. That covers
                # the game port the create just assigned, the RCON keys (enable-rcon /
                # rcon.port always enforced, rcon.password only filled in when the
                # archive's is missing or empty), and the resource-pack keys -- cleared,
                # because the freshly created server carries no assignment and the
                # source deployment's pack URL means nothing here. The file is read and
                # parsed on a thread: a file at the 4 MiB the dry run admits was
                # measured to hold the event loop for about 1.3 s.
                data = await asyncio.to_thread(
                    _with_platform_properties,
                    content,
                    game_port=game_port,
                    rcon_password=rcon_password(),
                )
            # Each member's write relies on the lifecycle lock; a loss stops the rest.
            await lock.ensure_held()
            await file_store.write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                content=data,
            )
    except (FileTooLargeError, InvalidFilePathError, UnreadableArchiveError):
        # Defensive: the pre-commit validate pass already rejected these as an
        # archive property (413/422) with no row created, so they should not
        # reach here; re-raise as-is rather than mask them as a seed failure.
        raise
    except Exception as exc:
        _logger.warning(
            "working-set publish failed; server row committed but working set "
            "is unpublished (delete it and create or import it again)",
            extra={"server_id": str(server_id.value)},
        )
        raise WorkingSetSeedFailedError(str(server_id.value)) from exc


async def add_plugin_rows(
    uow: UnitOfWork,
    *,
    server: Server,
    plugins: list[ServerPlugin],
    port_range: PortRange | None,
    now: dt.datetime,
    lock: HeldLifecycleLock,
) -> Server:
    """Add ``plugins``, the rows of a new server ``server``, in one commit.

    :meth:`ImportServer._import_plugins` documents the Geyser allocation and
    the failures, each :class:`WorkingSetSeedFailedError`. Returns the server
    as re-read under the creation's lifecycle lock ``lock``.
    """

    try:
        async with uow:
            # Re-fetch the current row so the whole-entity write-back in
            # allocate_bedrock_port_if_geyser writes back the row as stored, not the
            # create-time entity. The creation's hold keeps a PATCH out until it ends.
            fresh = await uow.servers.get_by_id(server.id)
            if fresh is None:
                raise ServerNotFoundError(str(server.id.value))
            for plugin in plugins:
                await uow.plugins.add(plugin)
                await allocate_bedrock_port_if_geyser(
                    uow,
                    server=fresh,
                    plugin=plugin,
                    port_range=port_range,
                    now=now,
                )
            # The rows rely on the lifecycle lock.
            await lock.ensure_held()
            await uow.commit()
        return fresh
    except (
        PortAlreadyTakenError,
        PortRangeExhaustedError,
        LifecycleLockLostError,
        ServerNotFoundError,
    ) as exc:
        _logger.warning(
            "adding the plugin rows failed (%s); server row committed but "
            "plugin rows are unpublished (delete it and create or import it again)",
            type(exc).__name__,
            extra={"server_id": str(server.id.value)},
        )
        raise _plugin_rows_failed(server.id, exc) from exc


def _plugin_rows_failed(
    server_id: ServerId, exc: Exception
) -> WorkingSetSeedFailedError:
    """The failure of a new server's plugin rows that ``exc`` caused."""

    if isinstance(exc, PortRangeExhaustedError):
        return CreationWithoutBedrockPortError(str(server_id.value))
    return WorkingSetSeedFailedError(str(server_id.value))


def _with_platform_properties(
    content: bytes | BinaryIO,
    *,
    game_port: int | None,
    rcon_password: str,
) -> bytes:
    """The ``server.properties`` ``content``, the platform's keys re-applied for a
    server with no resource pack (:func:`publish_working_set`)."""

    return apply_platform_properties(
        content if isinstance(content, bytes) else content.read(),
        game_port=game_port,
        rcon_password=rcon_password,
        resource_pack=None,
    )


@dataclass(frozen=True)
class _Metadata:
    """What an import creates. ``mc_version`` is ``None`` for an archive with
    no descriptor sent with no version: it is detected from the spill."""

    mc_edition: str
    mc_version: str | None
    server_type: str
    plugins: list[dict[str, object]] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    backup_retention: dict[str, int] | None = None
    schedules: list[object] = field(default_factory=list)


@dataclass(frozen=True)
class _Archive:
    """What an import's archive holds at R, its root or single top-level directory
    ``top`` (:func:`_top_level_directory`).

    ``metadata`` is its ``export_metadata.json``, ``None`` for an archive with
    none. ``has_properties`` and ``has_level_dat`` say whether a file is
    written at ``server.properties`` or ``level.dat`` below R, and
    ``server_type`` is the type detected from the names of the files below R,
    when asked for (:func:`~.import_detection.detected_server_type`).
    """

    top: str | None
    metadata: _Metadata | None
    has_properties: bool = False
    has_level_dat: bool = False
    server_type: ServerType | None = None


def _parse_metadata(
    content: BinaryIO, *, fields_given: bool = False, detect_type: bool = False
) -> _Archive:
    """Find the zip's R and read and validate its ``export_metadata.json``.

    R is the archive's root, or its single top-level directory
    (:func:`_top_level_directory`), and the descriptor is the file written at
    ``export_metadata.json`` below it, the last of several, however its name spells that
    path. With none the archive is no export, and ``metadata`` is ``None``; with
    ``detect_type`` its server type is then detected from the names of its files below
    R. One sent with ``fields_given``, a server type or a version, is
    :class:`ImportSourceError` ``descriptor_present``, before it is read: the descriptor
    names them.

    Raises :class:`InvalidExportMetadataError` (422) for an oversized metadata member,
    malformed JSON, a wrong/missing ``format`` version (legacy incompatibility is loud,
    not silent), a missing required field, more plugin entries than
    :data:`_MAX_PLUGIN_ENTRIES`, or more schedule entries than
    :data:`_MAX_SCHEDULE_ENTRIES`. A body the zip reader cannot read -- not a zip at
    all, truncated, or a damaged or encrypted metadata member -- is
    :class:`UnreadableArchiveError` (422), the error the working-set extraction raises
    for the same reader failures. The server_type / version themselves are validated
    downstream by the shared create path, so this only shape-checks them.
    """

    # A fault reading the spool is the OSError it was, never an archive that does not
    # read.
    with file_faults_kept_apart(content) as archive:
        try:
            with zipfile.ZipFile(archive) as zf:
                infos = zf.infolist()
                top = _top_level_directory(infos)
                at_r = _Placement(top=top)
                files = [
                    (info, at_r.destination(info.filename))
                    for info in infos
                    if not info.is_dir()
                ]
                paths = {path for _, path in files if path is not None}
                descriptors = [
                    info for info, path in files if path == EXPORT_METADATA_FILENAME
                ]
                if not descriptors:
                    return _Archive(
                        top=top,
                        metadata=None,
                        has_properties=_PROPERTIES_FILENAME in paths,
                        has_level_dat=_LEVEL_DAT_FILENAME in paths,
                        server_type=(
                            detected_server_type(paths) if detect_type else None
                        ),
                    )
                if fields_given:
                    raise ImportSourceError("descriptor_present")
                # Read the descriptor in bounded chunks rather than ``zf.read`` so a
                # decompression-bomb metadata member cannot be fully materialized in
                # memory before a size check (the same defence the working-set
                # extraction applies), in whatever method.
                raw = bytearray()
                with open_member(zf, archive, descriptors[-1]) as reader:
                    while True:
                        chunk = reader.read(_METADATA_CHUNK_BYTES)
                        if not chunk:
                            break
                        raw += chunk
                        if len(raw) > _MAX_METADATA_BYTES:
                            raise InvalidExportMetadataError("metadata too large")
        except _ZIP_READ_ERRORS as exc:
            raise UnreadableArchiveError("server import archive") from exc
    return _Archive(top=top, metadata=_checked_metadata(raw))


def _checked_metadata(raw: bytearray) -> _Metadata:
    """The descriptor ``raw``, parsed and checked (:func:`_parse_metadata`)."""

    # ``RecursionError`` is JSON nested deeper than the parser goes.
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise InvalidExportMetadataError("malformed metadata json") from exc
    if not isinstance(parsed, dict):
        raise InvalidExportMetadataError("metadata is not an object")
    if parsed.get("format") != EXPORT_FORMAT_VERSION:
        raise InvalidExportMetadataError(
            f"unsupported format: {parsed.get('format')!r}"
        )

    try:
        mc_edition = parsed["mc_edition"]
        mc_version = parsed["mc_version"]
        server_type = parsed["server_type"]
    except KeyError as exc:
        raise InvalidExportMetadataError(f"missing field: {exc.args[0]}") from exc
    if not all(
        isinstance(value, str) for value in (mc_edition, mc_version, server_type)
    ):
        raise InvalidExportMetadataError("metadata field is not a string")
    # Optional: an older archive may carry no plugins.
    plugins = parsed.get("plugins", [])
    if not isinstance(plugins, list):
        raise InvalidExportMetadataError("plugins is not a list")
    if len(plugins) > _MAX_PLUGIN_ENTRIES:
        raise InvalidExportMetadataError("too many plugin entries")
    # Optional too: an older archive carries none, and its copy gets this deployment's
    # defaults and no schedule.
    schedules = parsed.get("schedules", [])
    if not isinstance(schedules, list):
        raise InvalidExportMetadataError("schedules is not a list")
    if len(schedules) > _MAX_SCHEDULE_ENTRIES:
        raise InvalidExportMetadataError("too many schedule entries")
    return _Metadata(
        mc_edition=mc_edition,
        mc_version=mc_version,
        server_type=server_type,
        plugins=plugins,
        config=_checked_config(parsed.get("config", {})),
        backup_retention=_checked_retention(parsed.get("backup_retention")),
        schedules=schedules,
    )


def _checked_config(config: object) -> dict[str, Any]:
    """The descriptor's ``config``, held to what a create's is.

    It must be an object within the config bounds (:func:`validate_config`:
    64 KiB, 8 levels, no ``null``, finite numbers), with no NUL or lone
    surrogate in any string, keys included, which the row's JSON column cannot
    hold. A create's request is refused a lone surrogate before it reaches the
    bounds, and this one is not, so it is checked here first; so is its depth,
    by a walk that keeps its own stack, as the bounds' own walk recurses and
    fails at fewer levels than ``json.loads`` reads. Anything else is
    :class:`InvalidExportMetadataError`. A value this deployment refuses, such
    as a memory limit over its max, is the create's to drop
    (``CreateServer._drop_refused_config``).
    """

    if not _storable(config) or not _nests_within(config, MAX_CONFIG_DEPTH):
        raise InvalidExportMetadataError("config holds what no row can hold")
    try:
        return validate_config(config)
    except (ConfigTooLargeError, ConfigInvalidShapeError, ConfigNullValueError) as exc:
        raise InvalidExportMetadataError(f"config: {exc}") from exc


def _checked_retention(retention: object) -> dict[str, int] | None:
    """The descriptor's ``backup_retention``, as a policy write stores it.

    ``null`` is no policy. Anything else must be one
    (:meth:`RetentionPolicy.from_json`), or it is :class:`InvalidExportMetadataError`. A
    policy with a count over :data:`MAX_RETENTION_COUNT`, which a policy write refuses,
    is dropped with a ``WARNING``, as a config value this deployment refuses is: an
    older row may hold one, and a larger count costs every prune of the server more time
    on the event loop.
    """

    if retention is None:
        return None
    try:
        policy = RetentionPolicy.from_json(retention)
    except InvalidRetentionPolicyError as exc:
        raise InvalidExportMetadataError("backup_retention is no policy") from exc
    counts = (policy.keep_last or 0, policy.daily, policy.weekly, policy.monthly)
    if max(counts) > MAX_RETENTION_COUNT:
        _logger.warning(
            "dropped the backup_retention, whose counts pass the %d a policy "
            "takes: the server has no retention policy",
            MAX_RETENTION_COUNT,
        )
        return None
    return policy.to_json()


def _storable(value: object) -> bool:
    """Whether no string in ``value``, at any depth and keys included, carries a NUL or
    a lone surrogate, and no number in it is a NaN or an infinity.

    PostgreSQL text holds no NUL and UTF-8 encodes no lone surrogate, so a row or
    a JSON column carrying either is refused at the insert. So is a JSON column
    carrying a NaN or an infinity, which JSON does not have but Python's parser
    reads: ``NaN``, ``Infinity``, and a number past the float range (``1e400``).
    The walk keeps its own stack, so a deeply nested entry costs no recursion.
    """

    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if "\x00" in item or _has_lone_surrogate(item):
                return False
        elif isinstance(item, float):
            if not math.isfinite(item):
                return False
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return True


def _nests_within(value: object, levels: int = _MAX_PLUGIN_FIELD_DEPTH) -> bool:
    """Whether ``value`` nests at most ``levels`` levels, a scalar counted as one.

    The walk keeps its own stack, as :func:`_storable`'s does.
    """

    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > levels:
            return False
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return True


def _has_lone_surrogate(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _serialize_plugin(plugin: ServerPlugin) -> dict[str, object]:
    """Flatten a :class:`ServerPlugin` to a JSON-safe dict for export."""

    return {
        "rel_path": plugin.rel_path,
        "filename": plugin.filename,
        "display_name": plugin.display_name,
        "description": plugin.description,
        "loader_type": plugin.loader_type.value,
        "source": plugin.source.value,
        "source_project_id": plugin.source_project_id,
        "source_version_id": plugin.source_version_id,
        "version_number": plugin.version_number,
        "checksum_sha512": plugin.checksum_sha512,
        "sha256": plugin.sha256,
        "size_bytes": plugin.size_bytes,
        "enabled": plugin.enabled,
        "mod_identifier": plugin.mod_identifier,
        "provides": plugin.provides,
        "aliases": plugin.aliases,
        "provided_versions": plugin.provided_versions,
        "dependencies": plugin.dependencies,
        "mc_versions": plugin.mc_versions,
        "side": plugin.side,
        "mod_sides": plugin.mod_sides,
        "catalog_dependencies": plugin.catalog_dependencies,
    }


def _serialize_schedule(schedule: Schedule) -> dict[str, object]:
    """A schedule as the descriptor carries it: the fields of a schedule create's
    request, and whether it is enabled. No id, author or run time: those are the
    source's."""

    return {
        "name": schedule.name,
        "action": schedule.action.value,
        "cron": schedule.cadence.cron,
        "interval_seconds": schedule.cadence.interval_seconds,
        "timezone": schedule.timezone,
        "enabled": schedule.enabled,
        "command": schedule.command,
        "warning_steps": [
            {"offset_minutes": step.offset_minutes, "message": step.message}
            for step in schedule.warning_steps
        ],
        "only_when_running": schedule.only_when_running,
    }


def _export_descriptor(
    server: Server,
    plugins: list[ServerPlugin],
    schedules: list[Schedule] | None,
    *,
    now: dt.datetime,
) -> tuple[bytes, list[tuple[ServerPlugin, dict[str, object]]]]:
    """The ``export_metadata.json`` an export of ``server`` writes, and its trims.

    ``schedules`` ``None`` writes no ``schedules`` field: the exporter may not read
    them. More ``schedules`` than the ``_MAX_SCHEDULE_ENTRIES`` the import reads is
    :class:`ExportTooManySchedulesError`, before the descriptor is built. A descriptor
    past the ``_MAX_METADATA_BYTES`` the import reads gives up fields of its largest
    plugin entries (:func:`_fitted_plugin_entries`). Each trim is a row of ``plugins``
    and the step of :data:`_EXPORT_TRIMS` its entry took. One still past the cap is
    :class:`ExportMetadataTooLargeError`, since the import would refuse it.
    """

    if schedules is not None and len(schedules) > _MAX_SCHEDULE_ENTRIES:
        raise ExportTooManySchedulesError(str(server.id.value))
    metadata: dict[str, object] = {
        "format": EXPORT_FORMAT_VERSION,
        "name": server.name.value,
        "mc_edition": server.mc_edition,
        "mc_version": server.mc_version,
        "server_type": server.server_type.value,
        "exported_at": serialize_utc(now),
        # The row's settings, less the keys only the start path writes, and its backup
        # retention.
        "config": {
            key: value
            for key, value in server.config.items()
            if key not in SYSTEM_JAR_CONFIG_FIELDS
        },
        "backup_retention": server.backup_retention,
    }
    if schedules is not None:
        metadata["schedules"] = [_serialize_schedule(s) for s in schedules]
    metadata["plugins"] = [_serialize_plugin(p) for p in plugins]
    content = json.dumps(metadata, indent=2).encode("utf-8")
    if len(content) <= _MAX_METADATA_BYTES:
        return content, []
    metadata["plugins"], trims = _fitted_plugin_entries(metadata, plugins)
    content = json.dumps(metadata, indent=2).encode("utf-8")
    if len(content) > _MAX_METADATA_BYTES:
        raise ExportMetadataTooLargeError(str(server.id.value))
    return content, trims


def _fitted_plugin_entries(
    metadata: dict[str, object], plugins: list[ServerPlugin]
) -> tuple[list[dict[str, object]], list[tuple[ServerPlugin, dict[str, object]]]]:
    """The plugin entries of ``metadata``, trimmed toward ``_MAX_METADATA_BYTES``.

    ``metadata`` is the descriptor whose ``plugins`` are the entries of ``plugins``, in
    order, and its dump is past the cap the import reads. Each step of
    :data:`_EXPORT_TRIMS` is taken by the largest entry first, then the next largest,
    and a step is taken by every entry it changes before the next one starts, until the
    descriptor fits. Returned with the entries: each trim taken, as the row and the
    step. Entries still past the cap once every step is taken are returned as they are.
    """

    entries = list(cast(list[dict[str, object]], metadata["plugins"]))
    sizes = [_entry_bytes(entry) for entry in entries]
    trims: list[tuple[ServerPlugin, dict[str, object]]] = []
    # Past the "[]" of no entries, the list takes 2 bytes more than its entries.
    total = len(json.dumps({**metadata, "plugins": []}, indent=2)) + 2 + sum(sizes)
    for trim in _EXPORT_TRIMS:
        for i in sorted(range(len(entries)), key=lambda i: -sizes[i]):
            if total <= _MAX_METADATA_BYTES:
                return entries, trims
            if all(entries[i].get(key) == value for key, value in trim.items()):
                continue
            entries[i] = {**entries[i], **trim}
            size = _entry_bytes(entries[i])
            total -= sizes[i] - size
            sizes[i] = size
            trims.append((plugins[i], trim))
    return entries, trims


def _entry_bytes(entry: dict[str, object]) -> int:
    """The bytes ``entry`` takes in the descriptor's ``plugins``, its ``,\\n`` after.

    The descriptor is dumped with ``indent=2`` and ASCII only, where an entry
    is two levels deep: each of its lines is 4 spaces further in than in a dump
    of its own.
    """

    text = json.dumps(entry, indent=2)
    return len(text) + 4 * (text.count("\n") + 1) + 2


def _deserialize_plugin(
    raw: dict[str, object], *, server_id: ServerId, now: dt.datetime
) -> ServerPlugin:
    """Reconstruct a :class:`ServerPlugin` from an exported dict.

    ``raw`` is an entry :meth:`ImportServer._checked_plugin` returned. Its manifest
    fields are stored as an ingest stores a parsed jar's (:func:`stored_manifest`):
    within the same caps, and with ``dependencies`` cut to their first entries. An entry
    whose ``mod_identifier`` is longer than a parsed jar keeps is stored as an install
    of that jar is, identity-less: with no id, ``provides``, ``aliases``,
    ``mod_sides``, ``provided_versions``, ``dependencies`` or ``mc_versions``, as
    :meth:`ParsedManifest.empty` has them. Its other fields, ``side`` and the catalog's
    among them, are kept as exported, so the export of a server whose row holds such an
    id still imports. The row has neither hash: :meth:`ImportServer._import_plugins`
    takes them from the jar.
    """

    filename = str(raw["filename"])
    manifest = stored_manifest(
        ParsedManifest(
            mod_identifier=raw.get("mod_identifier") or "",  # type: ignore[arg-type]
            provides=raw.get("provides", []),  # type: ignore[arg-type]
            aliases=raw.get("aliases"),  # type: ignore[arg-type]
            mod_sides=raw.get("mod_sides"),  # type: ignore[arg-type]
            provided_versions=raw.get("provided_versions", {}),  # type: ignore[arg-type]
            mc_versions=raw.get("mc_versions", []),  # type: ignore[arg-type]
            dependencies=raw.get("dependencies", []),  # type: ignore[arg-type]
        )
    )
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=str(raw["rel_path"]),
        filename=filename,
        # Fitted to the display-name rule by the check.
        display_name=str(raw["display_name"]),
        description=raw.get("description"),  # type: ignore[arg-type]
        loader_type=LoaderType(raw.get("loader_type", "mod")),
        source=PluginSource(raw.get("source", "local")),
        source_project_id=raw.get("source_project_id"),  # type: ignore[arg-type]
        source_version_id=raw.get("source_version_id"),  # type: ignore[arg-type]
        version_number=raw.get("version_number"),  # type: ignore[arg-type]
        checksum_sha512=None,
        sha256=None,
        size_bytes=raw.get("size_bytes"),  # type: ignore[arg-type]
        enabled=bool(raw.get("enabled", True)),
        installed_by=None,
        created_at=now,
        updated_at=now,
        mod_identifier=manifest.mod_identifier or None,
        provides=manifest.provides,
        aliases=manifest.aliases,
        provided_versions=manifest.provided_versions,
        dependencies=manifest.dependencies,
        mc_versions=manifest.mc_versions,
        side=raw.get("side", "both"),  # type: ignore[arg-type]
        mod_sides=manifest.mod_sides,
        manifest_parser=manifest.parser,
        catalog_dependencies=raw.get("catalog_dependencies", []),  # type: ignore[arg-type]
    )
