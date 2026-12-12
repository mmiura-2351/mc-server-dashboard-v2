"""Plugin/mod content management use cases (issue #1150).

All mutations require the server at rest and hold the per-server lifecycle lock.
The at-rest gate and lock pattern mirrors the file and backup use cases.

Every mutation that changes a plugin's jar in the working set writes in one
order: it commits the row first, then changes the working set, and takes the
row back when that change fails (:func:`undo_on_failure`, issue #4001). A
store outage or refusal on that change is read back first, and a change that
landed keeps its row (issues #4231, #4817). A removal is the one exception: it
deletes the jar first, then the row (:class:`RemovePlugin`, issue #3317).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import hashlib
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import BinaryIO, cast

from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.files import _refuse_unstorable
from mc_server_dashboard_api.servers.application.plugin_cache import (
    ingest_into_cache,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    PluginValidation,
    validate_plugin_set,
)
from mc_server_dashboard_api.servers.application.spooled_upload import (
    hexdigest_off_loop,
    size_of,
)
from mc_server_dashboard_api.servers.application.storage_backend_errors import (
    is_storage_backend_error,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileTooLargeError,
    InvalidFilePathError,
    InvalidPluginSideError,
    PluginAlreadyExistsError,
    PluginCacheBlobNotFoundError,
    PluginJarNameTakenError,
    PluginNotFoundError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
    content_dir_for_server_type,
    current_working_set_path,
    is_geyser_plugin,
    loader_type_for_server_type,
    modrinth_loader_for_server_type,
    sanitize_plugin_filename,
    strip_disabled_suffix,
    working_set_path,
    working_set_present,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.ports import (
    PortRange,
    pick_lowest_free_port,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    ServerType,
)

_LOG = logging.getLogger(__name__)

# Plugin upload size cap: same as the file upload cap (512 MiB).
MAX_PLUGIN_BYTES = 512 * 1024 * 1024

# The accepted values for a manual side override (issue #1308).
_VALID_SIDES: frozenset[str] = frozenset({"server", "client", "both"})


async def _load(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> Server:
    server = await uow.servers.get_by_id(server_id)
    if server is None or server.community_id != community_id:
        raise ServerNotFoundError(str(server_id.value))
    return server


async def _reconcile_working_set(
    *,
    file_store: FileStore,
    cache: PluginCacheStore,
    community_id: CommunityId,
    server_id: ServerId,
    sha256: str | None,
    current_path: str | None,
    desired_path: str | None,
) -> None:
    """Drive the working-set file from its current location to the desired one.

    A single reconcile step (issue #1308) replaces the per-transition file ops so
    ``TogglePlugin`` / ``SetPluginSide`` / ``UpdatePlugin`` stay consistent:

    * desired absent, currently present -> remove.
    * desired present, currently absent -> materialize the cached bytes.
    * desired present elsewhere         -> rename (no content buffering).
    * already at the desired path / both absent -> noop.

    ``current_path`` / ``desired_path`` are derived from ``(enabled, side)`` via
    :func:`current_working_set_path` / :func:`working_set_path`, so the on-disk
    file always matches the plugin's recorded state and the rename branch never
    targets its own path.

    The name a materialize or a rename creates is checked before this step
    (:func:`_reconcile_or_take_back`).
    """

    if current_path == desired_path:
        return

    if desired_path is None:
        # Remove the working-set file (the cached blob stays).
        try:
            await file_store.delete_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=current_path,  # type: ignore[arg-type]
            )
        except ServerFileNotFoundError:
            pass
        return

    if current_path is None:
        # Materialize from the content-addressed cache.
        if sha256 is None:
            return
        content = b"".join([chunk async for chunk in cache.open(sha256)])
        await file_store.write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=desired_path,
            content=content,
        )
        return

    # Rename within the working set (issue #1164): use rename_file to avoid
    # reading the full JAR into memory and to skip version retention (a rename
    # does not change the content). If the on-disk file is missing (e.g.
    # external deletion via Files API or a backup restore), fall back to
    # materializing from the content-addressed cache instead of 500-ing
    # (issue #1331 defence-in-depth).
    try:
        await file_store.rename_file(
            community_id=community_id,
            server_id=server_id,
            from_path=current_path,
            to_path=desired_path,
        )
    except ServerFileNotFoundError:
        if sha256 is None:
            return
        content = b"".join([chunk async for chunk in cache.open(sha256)])
        await file_store.write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=desired_path,
            content=content,
        )


async def _reconcile_or_take_back(
    uow: UnitOfWork,
    undo: Callable[[], Awaitable[None]],
    *,
    file_store: FileStore,
    cache: PluginCacheStore,
    community_id: CommunityId,
    server_id: ServerId,
    sha256: str | None,
    clean_path: str,
    current_path: str | None,
    desired_path: str | None,
) -> None:
    """Reconcile the working set after an enable, a disable or a side change.

    The row is committed, so a failed step takes it back with ``undo``
    (:func:`undo_on_failure`). A materialize or a rename creates
    ``desired_path``, so it checks the name first. The name must pass the
    member-name rule, as a name a files-API door creates must (issue #4008): it
    is the stored ``rel_path`` with or without ``.disabled``, and not every door
    that records a row bounds that name, as a restore's ghost jar keeps the name
    it came with. Anything at the name but a copy of the jar is refused
    (:func:`refuse_what_is_in_the_way`, issues #4680, #4684).

    The check runs in an undo of its own (issue #4699). It changes nothing, so
    an outage there is read back by checking the name again, and anything in
    the way is refused as without the outage. The step itself is read back by
    :func:`reconciled`, which takes what stands at the name for the jar, and
    that holds only once the name has been checked.
    """

    async def check() -> None:
        if desired_path is None or desired_path == current_path:
            return
        _refuse_unstorable(desired_path, is_dir=False)
        if current_path is None and sha256 is None:
            return
        # A copy of the jar at the name it moves to may also have been left by
        # a rename stopped between its copy and its delete (issue #4680).
        await refuse_what_is_in_the_way(
            file_store,
            community_id=community_id,
            server_id=server_id,
            rel_path=desired_path,
            sha256=sha256,
            moved_from=current_path,
        )

    async def checked_again() -> bool:
        await check()
        return False

    async with undo_on_failure(uow, undo, landed=checked_again, server_id=server_id):
        await check()
    async with undo_on_failure(
        uow,
        undo,
        landed=lambda: reconciled(
            file_store,
            community_id=community_id,
            server_id=server_id,
            clean_path=clean_path,
            current_path=current_path,
            desired_path=desired_path,
        ),
        server_id=server_id,
    ):
        await _reconcile_working_set(
            file_store=file_store,
            cache=cache,
            community_id=community_id,
            server_id=server_id,
            sha256=sha256,
            current_path=current_path,
            desired_path=desired_path,
        )


async def allocate_bedrock_port_if_geyser(
    uow: UnitOfWork,
    *,
    server: Server,
    plugin: ServerPlugin,
    port_range: PortRange | None,
    now: dt.datetime,
) -> None:
    """Allocate the server's public Bedrock UDP port when Geyser arrives (#1541).

    Installing Geyser as a normal plugin is the Bedrock enablement switch: when
    the freshly ingested ``plugin`` is Geyser, the deployment gate is on
    (``port_range`` is non-None -- relay enabled + Bedrock capability), and the
    server holds no port yet, the lowest free port in the dedicated UDP window is
    staged onto the server row. Runs inside the install transaction so the plugin
    row and the port commit atomically; ``UNIQUE(bedrock_port)`` backstops a
    concurrent racer. Raises :class:`PortRangeExhaustedError` (aborting the
    install) when the window has no free port.
    """

    if port_range is None or server.bedrock_port is not None:
        return
    if not is_geyser_plugin(plugin):
        return
    taken = await uow.servers.list_bedrock_ports()
    server.bedrock_port = pick_lowest_free_port(port_range, taken=taken)
    server.updated_at = now
    await uow.servers.update(server)


async def release_bedrock_port_if_no_geyser(
    uow: UnitOfWork, *, server: Server, now: dt.datetime
) -> None:
    """Release the server's Bedrock port once no Geyser is left (issue #1541).

    Removing Geyser switches the server Bedrock-off: when none of the server's
    plugin rows, as the transaction now holds them, is Geyser, its
    ``bedrock_port`` is set back to NULL in the same transaction. Unconditional
    on the deployment gate: a port allocated while the gate was on must not leak
    if the gate is off now.
    """

    if server.bedrock_port is None:
        return
    remaining = await uow.plugins.list_for_server(server.id)
    if any(is_geyser_plugin(p) for p in remaining):
        return
    server.bedrock_port = None
    server.updated_at = now
    await uow.servers.update(server)


@contextlib.asynccontextmanager
async def undo_on_failure(
    uow: UnitOfWork,
    undo: Callable[[], Awaitable[None]],
    *,
    landed: Callable[[], Awaitable[bool]],
    server_id: ServerId,
) -> AsyncIterator[None]:
    """Take a committed plugin change back when the working-set step fails.

    The one order every plugin mutation that changes a jar's file writes in
    (issue #4001): install, catalog install, update, enable, disable and side
    change. The row commits first, so a failed commit leaves no file that no row
    describes (issues #1706, #1826). The working-set step then runs inside this
    block: the write for an install or an update, the reconcile (a rename, a
    write from the cache or a delete) for the others. Whenever that step raises,
    ``undo`` writes the row back as it was before the request, which commits too,
    still under the lifecycle lock, and the failure goes on to the caller.

    A store outage says nothing about whether the step was applied (the
    :class:`FileStore` port): its answer can be lost after it landed, or its last
    call can fail after the change. Nor does a refusal the store client lets
    through, such as a 403 on a rename's delete after its copy (issue #4817).
    So the working set is read back first (``landed``, issue #4231). A step
    that landed keeps its row, and the block ends as on success, so the row and
    the file agree and the request succeeds. One that did not land, or whose
    read-back fails too, is taken back as above, so a repeat converges, and the
    edge answers the outage ``503 storage_unavailable`` (issue #3317), or the
    refusal as itself. An update removes its old file in a
    block of its own, after the write's: a failure there takes the row back to
    the old version and leaves the new file beside the old one, and a repeat
    writes the new file again and removes the old one (issue #4472). A
    read-back that finds a file in the jar's way, as checking a name again
    can (issue #4699), takes the row back too, and the edge answers that
    refusal, ``409 destination_exists``.

    A jar missing from the content-addressed cache as well is not undone (issue
    #3437): no retry can bring its bytes back, so the change stands, and the edge
    answers ``409 plugin_jar_missing``.
    """

    try:
        yield
    except PluginCacheBlobNotFoundError:
        raise
    except Exception as exc:
        answer: Exception = exc
        if isinstance(
            exc, ServerFileStorageUnavailableError
        ) or is_storage_backend_error(exc):
            try:
                if await _read_back(landed):
                    _LOG.warning(
                        "the store answered a plugin's working-set step with an "
                        "outage or a refusal, but the step landed; the change "
                        "stands",
                        exc_info=True,
                        extra={"server_id": str(server_id.value)},
                    )
                    return
            except PluginJarNameTakenError as refusal:
                answer = refusal
        await undo()
        await uow.commit()
        raise answer


async def _read_back(landed: Callable[[], Awaitable[bool]]) -> bool:
    """``landed()``, or ``False`` when the read-back fails too: unsure is undone.

    A read-back that finds a file in the jar's way raises that refusal.
    """

    try:
        return await landed()
    except PluginJarNameTakenError:
        raise
    except Exception:
        return False


async def holds_jar(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
    sha256: str,
) -> bool:
    """Whether the working set's ``rel_path`` holds the jar ``sha256`` names.

    The read-back of an install's or an update's write (issue #4231). It checks
    the bytes, not the name: an update can keep its file's name, and a file
    already at the name is not the jar.
    """

    found = await _sha256_of(
        file_store, community_id=community_id, server_id=server_id, rel_path=rel_path
    )
    return found == sha256


async def refuse_what_is_in_the_way(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
    sha256: str | None,
    moved_from: str | None = None,
    own_name: bool = False,
) -> None:
    """Refuse to put a jar at ``rel_path`` while something else stands there.

    A file, a folder or a symlink at the name is refused as the files routes
    refuse an existing destination, with :class:`PluginJarNameTakenError`,
    before a write or a move would replace it (issues #4680, #4684). A copy of
    the jar is not in the way, and the write or the move goes on over it: a file
    that holds the jar ``sha256`` names or, when that is not its hash, the same
    bytes as the file at ``moved_from`` that a move takes there. A write that
    landed but was taken back, as its read-back failed too (issue #4231), leaves
    such a copy, and so does a move stopped between its copy and its delete.
    At the plugin's ``own_name``, which an update that keeps its file name
    writes the new jar to, any file is the plugin's own jar, whatever its
    bytes, and is not read through: only a folder or a symlink is in the way
    (issue #4679).
    """

    if not await file_store.path_exists(
        community_id=community_id, server_id=server_id, rel_path=rel_path
    ):
        return
    if not await _is_a_file(
        file_store, community_id=community_id, server_id=server_id, rel_path=rel_path
    ):
        raise PluginJarNameTakenError(rel_path)
    if own_name:
        return
    found = await _sha256_of(
        file_store,
        community_id=community_id,
        server_id=server_id,
        rel_path=rel_path,
    )
    own_copy = found is not None and (
        found == sha256
        or (
            moved_from is not None
            and found
            == await _sha256_of(
                file_store,
                community_id=community_id,
                server_id=server_id,
                rel_path=moved_from,
            )
        )
    )
    if not own_copy:
        raise PluginJarNameTakenError(rel_path)


async def _is_a_file(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
) -> bool:
    """Whether the entry that stands at ``rel_path`` is a file.

    The store names no entry's kind without reading it (a listing describes a
    symlink as a file), so this opens the file and reads its first chunk at
    most: a folder reads as missing, and the read refuses a symlink.
    """

    stream = cast(
        "AsyncGenerator[bytes, None]",
        file_store.open_file_stream(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        ),
    )
    try:
        async with contextlib.aclosing(stream):
            await anext(stream, b"")
    except (ServerFileNotFoundError, InvalidFilePathError):
        return False
    return True


async def _sha256_of(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
) -> str | None:
    """The SHA-256 of the working set's file ``rel_path``, ``None`` with none there.

    Hashed a chunk at a time off the loop, as ingest does, since a jar can be
    near the 512 MiB cap.
    """

    hasher = hashlib.sha256()
    stream = cast(
        "AsyncGenerator[bytes, None]",
        file_store.open_file_stream(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        ),
    )
    try:
        async with contextlib.aclosing(stream):
            async for chunk in stream:
                await asyncio.to_thread(hasher.update, chunk)
    except ServerFileNotFoundError:
        return None
    return hasher.hexdigest()


async def reconciled(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    clean_path: str,
    current_path: str | None,
    desired_path: str | None,
) -> bool:
    """Whether a reconcile from ``current_path`` to ``desired_path`` landed.

    The read-back of an enable, a disable or a side change (issue #4231). It
    looks at the clean path when the step creates or removes it, as that is the
    name the server loads, and otherwise at the one path the step touches. The
    step landed when that path is present exactly when it is the desired one. A
    rename stopped between its copy and its delete leaves both names, and the
    clean one decides: the ``.disabled`` copy is inert. It takes what stands at
    the desired path for the jar, so a step that creates that path is read back
    this way only once the name has been checked (issue #4699).
    """

    touched = [path for path in (current_path, desired_path) if path is not None]
    probe = clean_path if clean_path in touched else touched[0]
    present = await file_store.path_exists(
        community_id=community_id, server_id=server_id, rel_path=probe
    )
    return present == (probe == desired_path)


async def withdraw_install(
    uow: UnitOfWork,
    *,
    server: Server,
    plugin_id: PluginId,
    bedrock_port: int | None,
    now: dt.datetime,
) -> None:
    """Take back an install's row, and the Bedrock port it allocated (#1541).

    ``bedrock_port`` is the server's port as it was before the install; a Geyser
    install that allocated one (:func:`allocate_bedrock_port_if_geyser`) gives it
    back.
    """

    await uow.plugins.delete(plugin_id)
    if server.bedrock_port != bedrock_port:
        server.bedrock_port = bedrock_port
        server.updated_at = now
        await uow.servers.update(server)


@dataclass(frozen=True)
class ListPlugins:
    """List installed plugins for a server (plugin:read)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[ServerPlugin]:
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
            # Verify this server type supports plugins (raises if not).
            content_dir_for_server_type(server.server_type)
            return await self.uow.plugins.list_for_server(server_id)


@dataclass(frozen=True)
class ValidatePluginSet:
    """Validate a server's installed plugin set (plugin:read, issue #1307).

    Loads the server (for its loader + MC version) and its installed plugins,
    then runs the pure :func:`validate_plugin_set` phase-B checklist. Display
    only: it never mutates the set. Runnable on demand from the WebUI and at
    assignment time after an install/update.
    """

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> PluginValidation:
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
            # Verify this server type supports plugins (raises if not).
            content_dir_for_server_type(server.server_type)
            plugins = await self.uow.plugins.list_for_server(server_id)
        return validate_plugin_set(
            server_type=server.server_type.value,
            mc_version=server.mc_version,
            plugins=plugins,
        )


@dataclass(frozen=True)
class GetPlugin:
    """Fetch a single installed plugin by id (plugin:read)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, plugin_id: PluginId
    ) -> ServerPlugin:
        async with self.uow:
            await _load(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        return plugin


@dataclass(frozen=True)
class InstallPlugin:
    """Install a local plugin jar into the server's content directory.

    ``bedrock_port_range`` is the deployment's assignable Bedrock UDP window
    (issue #1541), or ``None`` when the Bedrock deployment gate is off; a Geyser
    jar detected at ingest allocates the server's ``bedrock_port`` from it.

    The jar's manifest is parsed before the lifecycle lock is taken (issue
    #3912). Opening the jar parses its whole zip directory, seconds for a crafted
    jar near the cap, so the parse runs on the archive-validation pool, and it
    can wait there as long as the slowest validation ahead of it. Holding the
    lock and an open unit of work meanwhile would pin two DB connections for that
    wait, with nothing bounding how many installs wait. So a short unit of work
    first loads the server (404) and makes every check :meth:`_installable_path`
    makes, so an install that would be refused is refused before its body waits
    for the pool (issue #3936). The parse then runs holding nothing. A server's
    type never changes after create, so the loader resolved first stays right.
    Under the lock every check is made again on the server as it is then, since a
    start, a delete or another install can land while the parse runs.

    Both hashes of the jar run off the event loop, as each takes seconds for a
    jar near the cap (issue #3936).

    ``content`` is the request's spooled upload (issue #3365), which the request
    owns. The manifest parse, the hashes, the cache and the working-set write
    each read it a chunk at a time, so what an install holds in memory does not
    grow with the jar's size.
    """

    uow: UnitOfWork
    file_store: FileStore
    cache: PluginCacheStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    bedrock_port_range: PortRange | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        filename: str,
        display_name: str,
        content: BinaryIO,
        installed_by: uuid.UUID | None = None,
    ) -> ServerPlugin:
        size = size_of(content)
        if size > MAX_PLUGIN_BYTES:
            raise FileTooLargeError(str(size))
        if not filename.lower().endswith(".jar"):
            raise InvalidFilePathError(filename)
        filename = sanitize_plugin_filename(filename)

        # Parse the jar manifest for dependency metadata (issue #1307), holding
        # no lock and no unit of work (see the docstring, issues #3912, #3936).
        # Tolerant of an unreadable jar (the install still proceeds).
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
            await self._installable_path(server, filename)
        loader = modrinth_loader_for_server_type(server.server_type)
        manifest = await run_archive_validation(
            parse_manifest_at_ingest, content, loader=loader
        )

        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load(self.uow, community_id, server_id)
                rel_path = await self._installable_path(server, filename)
                loader_type = loader_type_for_server_type(server.server_type)

                # Ingest into the content-addressed cache (dedup-on-ingest). The
                # jar is the byte source for the working set; a client-only mod is
                # cached but never deployed (issue #1306, #1308).
                sha256 = await ingest_into_cache(self.cache, content)

                # Paper plugins are always server-side only (issue #1342).
                if server.server_type is ServerType.PAPER:
                    side: PluginSide = "server"
                else:
                    side = manifest.side

                # A file that is not this jar at the name the jar is written to
                # is refused before the row is added (issue #4684).
                if working_set_present(enabled=True, side=side):
                    await refuse_what_is_in_the_way(
                        self.file_store,
                        community_id=community_id,
                        server_id=server_id,
                        rel_path=rel_path,
                        sha256=sha256,
                    )

                checksum = await hexdigest_off_loop(content, "sha512")
                now = self.clock.now()

                plugin = ServerPlugin(
                    id=PluginId.new(),
                    server_id=server_id,
                    rel_path=rel_path,
                    filename=filename,
                    display_name=display_name,
                    description=None,
                    loader_type=loader_type,
                    source=PluginSource.LOCAL,
                    source_project_id=None,
                    source_version_id=None,
                    version_number=None,
                    checksum_sha512=checksum,
                    sha256=sha256,
                    size_bytes=size,
                    enabled=True,
                    installed_by=installed_by,
                    created_at=now,
                    updated_at=now,
                    mod_identifier=manifest.mod_identifier or None,
                    provides=manifest.provides,
                    provided_versions=manifest.provided_versions,
                    dependencies=manifest.dependencies,
                    mc_versions=manifest.mc_versions,
                    side=side,
                )
                bedrock_port = server.bedrock_port
                await self.uow.plugins.add(plugin)
                # Geyser detection (issue #1541): a Geyser jar switches the
                # server Bedrock-on, allocating its public UDP port in the same
                # transaction as the plugin row.
                await allocate_bedrock_port_if_geyser(
                    self.uow,
                    server=server,
                    plugin=plugin,
                    port_range=self.bedrock_port_range,
                    now=now,
                )
                # The row and the working-set write right behind it rely on the
                # lifecycle lock (issue #3927).
                await lock.ensure_held()
                await self.uow.commit()
                # Side-aware deploy (issue #1308): only a server-relevant,
                # enabled jar goes into the working set; a client-only jar is
                # tracked + cached but never written there. The write follows
                # the commit so a commit failure cannot orphan a working-set
                # jar with no DB row (issue #1706), and a failed write takes
                # the row back out (issue #4001) unless the jar landed (#4231).
                if working_set_present(enabled=True, side=side):
                    async with undo_on_failure(
                        self.uow,
                        lambda: withdraw_install(
                            self.uow,
                            server=server,
                            plugin_id=plugin.id,
                            bedrock_port=bedrock_port,
                            now=now,
                        ),
                        landed=lambda: holds_jar(
                            self.file_store,
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=rel_path,
                            sha256=sha256,
                        ),
                        server_id=server_id,
                    ):
                        # ``<content dir>/<filename>``: one level deep, under a
                        # name the route bounds to the plugin rule's 246 bytes,
                        # so the member-name rule admits it and its ``.disabled``
                        # name, and this write does not ask it (issue #4008).
                        content.seek(0)
                        await self.file_store.write_file(
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=rel_path,
                            content=content,
                        )
                return plugin

    async def _installable_path(self, server: Server, filename: str) -> str:
        """The path the jar installs at, or the refusal the server answers with.

        422 ``unsupported_server_type`` for a type that runs no plugins, 409
        ``server_unsettled`` (or ``server_assigned``) for a server that is not at
        rest, 422 for a path the store refuses, and 409 ``plugin_already_exists``
        for a path a plugin already holds.
        """

        content_dir = content_dir_for_server_type(server.server_type)
        if not server.is_quiescent():
            raise server.not_quiescent_error(ServerFilesUnsettledError)
        rel_path = f"{content_dir}/{filename}"
        self.file_store.validate_rel_path(rel_path)
        if await self.uow.plugins.get_by_rel_path(server.id, rel_path) is not None:
            raise PluginAlreadyExistsError(rel_path)
        return rel_path


@dataclass(frozen=True)
class RemovePlugin:
    """Remove an installed plugin (delete jar + DB record).

    Removing Geyser switches the server Bedrock-off (issue #1541): the server's
    ``bedrock_port`` is released (set back to NULL) in the same transaction,
    unless another installed Geyser jar remains.

    The jar goes first, then the row (the owner's decision on issue #3317), so
    a removal never leaves a jar that no row describes. A store outage on the
    delete is read back, as a plugin change's is (issue #4231): a delete that
    landed finishes the removal, and one that did not, or whose read-back fails
    too, commits nothing, so the row stays, with its jar unless that delete
    landed after all, and a repeat converges. A
    failed commit after the delete leaves the row without its jar until a
    repeat, which finds the jar gone and deletes the row.
    """

    uow: UnitOfWork
    file_store: FileStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
    ) -> None:
        # Another community's server is not found before the lock (issue #4220).
        async with self.uow:
            await _load(self.uow, community_id, server_id)
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)

                plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
                if plugin is None:
                    raise PluginNotFoundError(str(plugin_id.value))

                rel_path = plugin.rel_path
                # The jar delete and the commit behind it rely on the lifecycle
                # lock, as in InstallPlugin (issue #3927).
                await lock.ensure_held()
                # The jar goes before the row (issue #3317, see the docstring).
                try:
                    await self.file_store.delete_file(
                        community_id=community_id,
                        server_id=server_id,
                        rel_path=rel_path,
                    )
                except ServerFileNotFoundError:
                    pass  # jar already gone
                except ServerFileStorageUnavailableError:
                    if not await _read_back(
                        lambda: reconciled(
                            self.file_store,
                            community_id=community_id,
                            server_id=server_id,
                            clean_path=rel_path,
                            current_path=rel_path,
                            desired_path=None,
                        )
                    ):
                        raise
                    _LOG.warning(
                        "the store answered a plugin's jar delete with an outage, "
                        "but the jar is gone; the removal goes on",
                        exc_info=True,
                        extra={"server_id": str(server_id.value)},
                    )
                await self.uow.plugins.delete(plugin_id)
                # Release the Bedrock port when the last Geyser leaves (issue
                # #1541).
                if is_geyser_plugin(plugin):
                    await release_bedrock_port_if_no_geyser(
                        self.uow, server=server, now=self.clock.now()
                    )
                await self.uow.commit()


@dataclass(frozen=True)
class TogglePlugin:
    """Enable or disable a plugin, reconciling the working set to the new state.

    The desired on-disk state is a function of ``(enabled, side)`` (issue #1308):
    a server/both jar lives at the clean path when enabled and the ``.disabled``
    path when disabled; a client-only jar has no working-set file at all. The
    reconcile step computes the right action (rename / materialize-from-cache /
    remove / noop) from the current and desired paths, so enabling a jar that
    became server/both while disabled materializes from the cache rather than
    self-colliding on a no-op rename.
    """

    uow: UnitOfWork
    file_store: FileStore
    cache: PluginCacheStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
        enable: bool,
    ) -> ServerPlugin:
        # Another community's server is not found before the lock (issue #4220).
        async with self.uow:
            await _load(self.uow, community_id, server_id)
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)

                plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
                if plugin is None:
                    raise PluginNotFoundError(str(plugin_id.value))

                # Already in desired state: no-op.
                if plugin.enabled == enable:
                    return plugin

                clean_path = strip_disabled_suffix(plugin.rel_path)
                current_path = current_working_set_path(plugin)
                new_path = working_set_path(
                    clean_path=clean_path, enabled=enable, side=plugin.side
                )

                # Block a cross-plugin collision on the target path (a different
                # row already occupying it); the plugin's own row never counts.
                if new_path is not None and new_path != current_path:
                    existing = await self.uow.plugins.get_by_rel_path(
                        server_id, new_path
                    )
                    if existing is not None and existing.id != plugin.id:
                        raise PluginAlreadyExistsError(new_path)

                previous = dataclasses.replace(plugin)
                plugin.enabled = enable
                plugin.rel_path = new_path if new_path is not None else clean_path
                plugin.updated_at = self.clock.now()
                await self.uow.plugins.update(plugin)
                # As in InstallPlugin (issue #3927).
                await lock.ensure_held()
                await self.uow.commit()
                # Reconcile the working-set file after the DB commit so a
                # commit failure does not leave rel_path diverged (#1706), and
                # put the row back when the reconcile fails (#4001) unless it
                # landed (#4231).
                await _reconcile_or_take_back(
                    self.uow,
                    lambda: self.uow.plugins.update(previous),
                    file_store=self.file_store,
                    cache=self.cache,
                    community_id=community_id,
                    server_id=server_id,
                    sha256=plugin.sha256,
                    clean_path=clean_path,
                    current_path=current_path,
                    desired_path=new_path,
                )
                return plugin


@dataclass(frozen=True)
class SetPluginSide:
    """Override an installed plugin's side, re-materializing the working set.

    The side (``server`` / ``client`` / ``both``) governs working-set presence
    (issue #1308): the running server holds exactly the enabled jars with side in
    {``server``, ``both``}. Changing the side may flip that presence:

    * client -> {server, both} (and enabled): materialize the jar into the
      working set from the content-addressed cache.
    * {server, both} -> client: remove the working-set file.

    The cache is the byte source, so no re-upload is needed. At-rest gated like
    every other plugin mutation (409 ``server_unsettled`` while running).
    """

    uow: UnitOfWork
    file_store: FileStore
    cache: PluginCacheStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
        side: str,
    ) -> ServerPlugin:
        if side not in _VALID_SIDES:
            raise InvalidPluginSideError(side)
        new_side: PluginSide = side  # type: ignore[assignment]

        # Another community's server is not found before the lock (issue #4220).
        async with self.uow:
            await _load(self.uow, community_id, server_id)
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load(self.uow, community_id, server_id)
                # Paper plugins are always server-side only (issue #1342).
                if server.server_type is ServerType.PAPER and new_side != "server":
                    raise InvalidPluginSideError(
                        "paper servers only support server side"
                    )
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)

                plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
                if plugin is None:
                    raise PluginNotFoundError(str(plugin_id.value))

                if plugin.side == new_side:
                    return plugin

                clean_path = strip_disabled_suffix(plugin.rel_path)
                current_path = current_working_set_path(plugin)
                desired_path = working_set_path(
                    clean_path=clean_path, enabled=plugin.enabled, side=new_side
                )

                # Block a cross-plugin collision on the target path (a different
                # row already occupying it); the plugin's own row never counts.
                if desired_path is not None and desired_path != current_path:
                    existing = await self.uow.plugins.get_by_rel_path(
                        server_id, desired_path
                    )
                    if existing is not None and existing.id != plugin.id:
                        raise PluginAlreadyExistsError(desired_path)

                previous = dataclasses.replace(plugin)
                plugin.side = new_side
                plugin.rel_path = (
                    desired_path if desired_path is not None else clean_path
                )
                plugin.updated_at = self.clock.now()
                await self.uow.plugins.update(plugin)
                # As in InstallPlugin (issue #3927).
                await lock.ensure_held()
                await self.uow.commit()
                # Reconcile the working-set file after the DB commit so a
                # commit failure does not leave the file diverged (#1706), and
                # put the row back when the reconcile fails (#4001) unless it
                # landed (#4231).
                await _reconcile_or_take_back(
                    self.uow,
                    lambda: self.uow.plugins.update(previous),
                    file_store=self.file_store,
                    cache=self.cache,
                    community_id=community_id,
                    server_id=server_id,
                    sha256=plugin.sha256,
                    clean_path=clean_path,
                    current_path=current_path,
                    desired_path=desired_path,
                )
                return plugin
