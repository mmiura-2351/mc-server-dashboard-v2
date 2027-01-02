"""Plugin/mod content management use cases.

All mutations require the server at rest and hold the per-server lifecycle lock.

Every mutation that changes a plugin's jar in the working set writes in one
order: it commits the row first, then changes the working set, and takes the
row back when that change fails (:func:`undo_on_failure`). A store outage or
refusal on that change is read back first, and a change that landed keeps its
row. A removal is the one exception: it deletes the jar first, then the row
(:class:`RemovePlugin`).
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
from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.plugin_cache import (
    holds_intact_blob,
    ingest_into_cache,
)
from mc_server_dashboard_api.servers.application.plugin_java import (
    refuse_newer_java,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    PluginValidation,
    run_plugin_check,
    validate_plugin_set,
)
from mc_server_dashboard_api.servers.application.spooled_upload import (
    hexdigest_off_loop,
    size_of,
)
from mc_server_dashboard_api.servers.application.storage_backend_errors import (
    is_storage_backend_error,
)
from mc_server_dashboard_api.servers.application.unfinished import (
    FinishOwedSteps,
    finish_first,
    refuse_owed_steps,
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
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
    before_change,
    content_dir_for_server_type,
    current_working_set_path,
    has_enabled_geyser,
    is_geyser_plugin,
    loader_type_for_server_type,
    modrinth_loader_for_server_type,
    row_before_change,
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

# The accepted values for a manual side override.
_VALID_SIDES: frozenset[str] = frozenset({"server", "client", "both"})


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

    * desired absent, currently present -> remove, once the cache holds the jar's
      blob whole: a gone one, or one with other bytes, is stored again from the
      file first.
    * desired present, currently absent -> materialize the cached bytes.
    * desired present elsewhere         -> rename (no content buffering).
    * already at the desired path / both absent -> noop.

    ``current_path`` / ``desired_path`` are derived from ``(enabled, side)`` via
    :func:`current_working_set_path` / :func:`working_set_path`.

    The name a materialize or a rename creates is checked before this step
    (:func:`_reconcile_or_take_back`).
    """

    if current_path == desired_path:
        return

    if desired_path is None:
        # The file is the jar's only copy unless the cache holds its blob whole. The
        # side change stored the blob before its commit, and a plugin-cache GC pass
        # that read the rows and the blob's store time before that store can have
        # deleted it since. From the commit on, the row keeps a blob stored again. A
        # blob with other bytes is written again, as a plain put skips a held key.
        if sha256 is not None and not await holds_intact_blob(cache, sha256):
            try:
                content = await file_store.read_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path=current_path,  # type: ignore[arg-type]
                )
            except ServerFileNotFoundError:
                return
            await ingest_into_cache(cache, content, rewrite=True)
        # Remove the working-set file (the cached blob stays).
        try:
            await file_store.delete_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=current_path,  # type: ignore[arg-type]
                keep_version=False,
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
            keep_version=False,
        )
        return

    # A rename avoids reading the full JAR into memory and skips version retention
    # (the content does not change). If the on-disk file is missing (e.g. deleted
    # out of band), materialize from the content-addressed cache instead.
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
            keep_version=False,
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
    member-name rule, as a name a files-API door creates must: it is the stored
    ``rel_path`` with or without ``.disabled``, and not every door that records a
    row bounds that name, as a restore's ghost jar keeps the name it came with.
    Anything at the name but a copy of the jar is refused
    (:func:`refuse_what_is_in_the_way`).

    The check runs in an undo of its own. It changes nothing, so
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
        # a rename stopped between its copy and its delete.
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
    """Allocate the server's public Bedrock UDP port when it gets a Geyser it loads.

    A Geyser the server loads is the Bedrock enablement switch: when ``plugin``, as
    just installed, enabled or given another side, is one (:func:`has_enabled_geyser`),
    the deployment gate is on (``port_range`` is non-None -- relay enabled + Bedrock
    capability), and the server holds no port yet, the lowest free port in the
    dedicated UDP window is staged onto the server row. Runs inside the change's
    transaction so the plugin row and the port commit atomically;
    ``UNIQUE(bedrock_port)`` backstops a concurrent racer. Raises
    :class:`PortRangeExhaustedError` (aborting the change) when the window has no free
    port.
    """

    if port_range is None or server.bedrock_port is not None:
        return
    if not has_enabled_geyser([plugin]):
        return
    taken = await uow.servers.list_bedrock_ports()
    server.bedrock_port = pick_lowest_free_port(port_range, taken=taken)
    server.updated_at = now
    await uow.servers.update(server)


async def release_bedrock_port_if_no_geyser(
    uow: UnitOfWork, *, server: Server, now: dt.datetime
) -> None:
    """Release the server's Bedrock port once no Geyser is left.

    When none of the server's plugin rows, as the transaction now holds them, is
    Geyser, its ``bedrock_port`` is set back to NULL in the same transaction.
    Unconditional on the deployment gate: a port allocated while the gate was on
    must not leak if the gate is off now.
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

    Every plugin mutation that changes a jar's file writes in this one order,
    but for a removal: install, catalog install, update, enable, disable and side
    change. The row commits first, so a failed commit leaves no file that no row
    describes. The working-set step then runs inside this block: the write for an
    install or an update, the reconcile (a rename, a write from the cache or a
    delete) for the others. Whenever that step raises, ``undo`` writes the row back
    as it was before the request, which commits too, still under the lifecycle
    lock, and the failure goes on to the caller.

    A store outage says nothing about whether the step was applied (the
    :class:`FileStore` port): its answer can be lost after it landed, or its last
    call can fail after the change. Nor does a refusal the store client lets
    through, such as a 403 on a rename's delete after its copy. So the working set
    is read back first (``landed``). A step that landed keeps its row, and the
    block ends as on success, so the row and the file agree and the request
    succeeds. One that did not land, or whose read-back fails too, is taken back
    as above, so a repeat converges, and the edge answers the outage ``503
    storage_unavailable``, or the refusal as itself. An update removes its old file
    in a block of its own, after the write's: a failure there takes the row back to
    the old version and leaves the new file beside the old one, and a repeat
    writes the new file again and removes the old one. A read-back that finds a
    file in the jar's way, as checking a name again can, takes the row back too,
    and the edge answers that refusal, ``409 destination_exists``.

    A jar missing from the content-addressed cache as well is not undone: no retry
    can bring its bytes back, so the change stands, and the edge answers ``409
    plugin_jar_missing``.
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


@contextlib.asynccontextmanager
async def owing_files(uow: UnitOfWork, plugin: ServerPlugin) -> AsyncIterator[None]:
    """Clear the ``previous`` of a committed ``plugin`` once the block is done.

    The block runs the change's step on the jar's file. One that fails has taken the row
    back, ``previous`` included (:func:`undo_on_failure`), except for a jar missing
    from the cache, where the change stands. A process killed in the block leaves
    ``previous`` set, and :func:`settle_owed_changes` ends the change.
    """

    try:
        yield
    except PluginCacheBlobNotFoundError:
        await _clear_previous(uow, plugin)
        raise
    await _clear_previous(uow, plugin)


async def _clear_previous(uow: UnitOfWork, plugin: ServerPlugin) -> None:
    if plugin.previous is None:
        return
    plugin.previous = None
    try:
        await uow.plugins.update(plugin)
        await uow.commit()
    except Exception:
        # The row and the file agree, so settling the change later only clears it.
        _LOG.warning(
            "could not record that a plugin's change is done",
            exc_info=True,
            extra={"server_id": str(plugin.server_id.value)},
        )


async def settle_owed_changes(
    lock: HeldLifecycleLock,
    *,
    uow: UnitOfWork,
    file_store: FileStore,
    now: dt.datetime,
    community_id: CommunityId,
    server: Server,
) -> None:
    """End the plugin changes that a killed process left between row and file.

    Such a plugin has its ``previous`` set. As :func:`undo_on_failure` does, this reads
    the working set back: a change whose step landed keeps its row, and the file the
    plugin had before is deleted; any other is taken back, an install by removing its
    row, a move with the copy it left, so a repeat of the request converges. The plugin
    cache is not asked.

    Inside the caller's unit of work and lifecycle lock. Nothing on a server that is not
    quiescent, whose Worker's snapshot would publish over it. A store outage raises, and
    what is still owed stays so.
    """

    if not server.is_quiescent():
        return
    for plugin in await uow.plugins.list_for_server(server.id):
        if plugin.previous is None:
            continue
        old = row_before_change(plugin)
        path = current_working_set_path(plugin)
        old_path = current_working_set_path(old) if old is not None else None
        landed = await _step_landed(
            file_store,
            community_id=community_id,
            plugin=plugin,
            path=path,
            old=old,
            old_path=old_path,
        )
        await lock.ensure_held()
        if landed:
            if old_path is not None and old_path != path:
                with contextlib.suppress(ServerFileNotFoundError):
                    await file_store.delete_file(
                        community_id=community_id,
                        server_id=server.id,
                        rel_path=old_path,
                        keep_version=False,
                    )
            plugin.previous = None
            await uow.plugins.update(plugin)
        elif old is not None:
            if path is not None and path != old_path:
                await _delete_moved_copy(
                    file_store,
                    community_id=community_id,
                    plugin=plugin,
                    path=path,
                    moved_from=old_path,
                )
            await uow.plugins.update(old)
        else:
            await uow.plugins.delete(plugin.id)
            if is_geyser_plugin(plugin):
                await release_bedrock_port_if_no_geyser(uow, server=server, now=now)
        await uow.commit()
        _LOG.info(
            "%s a change of plugin %r that a killed process had left unfinished",
            "finished" if landed else "took back",
            plugin.display_name,
            extra={"server_id": str(server.id.value)},
        )


async def _delete_moved_copy(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    plugin: ServerPlugin,
    path: str,
    moved_from: str | None,
) -> None:
    """Delete the copy of the jar at ``path`` that a cut-off rename left, if any.

    The object backend renames by a copy and a delete.
    """

    try:
        await refuse_what_is_in_the_way(
            file_store,
            community_id=community_id,
            server_id=plugin.server_id,
            rel_path=path,
            sha256=plugin.sha256,
            moved_from=moved_from,
        )
        await file_store.delete_file(
            community_id=community_id,
            server_id=plugin.server_id,
            rel_path=path,
            keep_version=False,
        )
    except (PluginJarNameTakenError, ServerFileNotFoundError):
        pass  # another file, or none


async def _step_landed(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    plugin: ServerPlugin,
    path: str | None,
    old: ServerPlugin | None,
    old_path: str | None,
) -> bool:
    """Whether the file step of the change that ``plugin`` owes landed.

    An install or an update wrote the jar at ``path``, which is told by its bytes. Any
    other change moved, wrote or removed the same jar (:func:`reconciled`).
    """

    if path is not None and (old is None or old.sha256 != plugin.sha256):
        return plugin.sha256 is not None and await holds_jar(
            file_store,
            community_id=community_id,
            server_id=plugin.server_id,
            rel_path=path,
            sha256=plugin.sha256,
        )
    return await reconciled(
        file_store,
        community_id=community_id,
        server_id=plugin.server_id,
        clean_path=strip_disabled_suffix(plugin.rel_path),
        current_path=old_path,
        desired_path=path,
    )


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

    The read-back of an install's or an update's write. It checks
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
    before a write or a move would replace it. A copy of the jar is not in the
    way, and the write or the move goes on over it: a file that holds the jar
    ``sha256`` names or, when that is not its hash, the same bytes as the file at
    ``moved_from`` that a move takes there. A write that landed but was taken back,
    as its read-back failed too, leaves such a copy, and so does a move stopped
    between its copy and its delete. At the plugin's ``own_name``, which an update
    that keeps its file name writes the new jar to, any file is the plugin's own
    jar, whatever its bytes, and is not read through: only a folder or a symlink is
    in the way.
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

    The read-back of an enable, a disable or a side change. It
    looks at the clean path when the step creates or removes it, as that is the
    name the server loads, and otherwise at the one path the step touches. The
    step landed when that path is present exactly when it is the desired one. A
    rename stopped between its copy and its delete leaves both names, and the
    clean one decides: the ``.disabled`` copy is inert. It takes what stands at
    the desired path for the jar, so a step that creates that path is read back
    this way only once the name has been checked.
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
    """Take back an install's row, and the Bedrock port it allocated.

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
            server = await load_server(self.uow, community_id, server_id)
            # Refuses a server type that takes no plugins.
            content_dir_for_server_type(server.server_type)
            return await self.uow.plugins.list_for_server(server_id)


@dataclass(frozen=True)
class ValidatePluginSet:
    """Validate a server's installed plugin set (plugin:read).

    Loads the server and its installed plugins, then runs the pure
    :func:`validate_plugin_set`. It never changes the set.
    """

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> PluginValidation:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            # Refuses a server type that takes no plugins.
            content_dir_for_server_type(server.server_type)
            plugins = await self.uow.plugins.list_for_server(server_id)
        # In a thread, so that a costly set does not hold the event loop.
        return await run_plugin_check(
            validate_plugin_set,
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
            await load_server(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        return plugin


@dataclass(frozen=True)
class InstallPlugin:
    """Install a local plugin jar into the server's content directory.

    ``bedrock_port_range`` is the deployment's assignable Bedrock UDP window, or
    ``None`` when the Bedrock deployment gate is off; a Geyser jar allocates the
    server's ``bedrock_port`` from it.

    The jar's manifest is parsed before the lifecycle lock is taken. Opening the
    jar parses its whole zip directory, seconds for a crafted jar near the cap, so
    the parse runs on the archive-validation pool, and it can wait there as long as
    the slowest validation ahead of it. Holding the lock and an open unit of work
    meanwhile would pin two DB connections for that wait. So a short unit of work
    first loads the server (404) and makes every check :meth:`_installable_path`
    makes, so an install that would be refused is refused before its body waits
    for the pool. The parse then runs holding nothing. A server's type never
    changes after create, so the loader resolved first stays right. Under the lock
    every check is made again on the server as it is then, since a start, a delete
    or another install can land while the parse runs.

    Both hashes of the jar run off the event loop, as each takes seconds for a jar
    near the cap.

    ``content`` is the request's spooled upload, which the request owns. The
    manifest parse, the hashes, the cache and the working-set write each read it a
    chunk at a time, so what an install holds in memory does not grow with the
    jar's size.
    """

    uow: UnitOfWork
    file_store: FileStore
    cache: PluginCacheStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    bedrock_port_range: PortRange | None = None
    finish: FinishOwedSteps | None = None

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

        await finish_first(
            self.uow, self.finish, community_id=community_id, server_id=server_id
        )

        # Holds no lock and no unit of work while it parses (see the docstring).
        # Tolerant of an unreadable jar (the install still proceeds).
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            await self._installable_path(server, filename)
        loader = modrinth_loader_for_server_type(server.server_type)
        manifest = await run_archive_validation(
            parse_manifest_at_ingest, content, loader=loader
        )
        await run_archive_validation(
            refuse_newer_java,
            content,
            server_type=server.server_type,
            mc_version=server.mc_version,
        )

        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                await refuse_owed_steps(self.uow, server)
                rel_path = await self._installable_path(server, filename)
                loader_type = loader_type_for_server_type(server.server_type)

                # A client-only mod is cached but never deployed. A blob already
                # cached is written again, which restarts its store time, so the
                # plugin-cache GC does not take it for an old orphan before the row
                # commits.
                sha256 = await ingest_into_cache(self.cache, content, rewrite=True)

                # Paper plugins are always server-side.
                if server.server_type is ServerType.PAPER:
                    side: PluginSide = "server"
                else:
                    side = manifest.side

                # A file that is not this jar at the name the jar is written to
                # is refused before the row is added.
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
                    aliases=manifest.aliases,
                    provided_versions=manifest.provided_versions,
                    dependencies=manifest.dependencies,
                    mc_versions=manifest.mc_versions,
                    side=side,
                    mod_sides=manifest.mod_sides,
                    manifest_parser=manifest.parser,
                )
                if working_set_present(enabled=True, side=side):
                    plugin.previous = before_change(plugin, None)
                bedrock_port = server.bedrock_port
                await self.uow.plugins.add(plugin)
                # A Geyser jar allocates the server's public UDP port in the same
                # transaction as the plugin row.
                await allocate_bedrock_port_if_geyser(
                    self.uow,
                    server=server,
                    plugin=plugin,
                    port_range=self.bedrock_port_range,
                    now=now,
                )
                # The row and the working-set write right behind it rely on the
                # lifecycle lock.
                await lock.ensure_held()
                await self.uow.commit()
                # Only a server-relevant jar goes into the working set; a
                # client-only jar is tracked and cached but never written there.
                # The write follows the commit so a commit failure cannot leave a
                # working-set jar with no row, and a failed write takes the row
                # back out unless the jar landed.
                if working_set_present(enabled=True, side=side):
                    async with (
                        owing_files(self.uow, plugin),
                        undo_on_failure(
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
                        ),
                    ):
                        # ``<content dir>/<filename>``: one level deep, under a
                        # name the route bounds to the plugin rule's 246 bytes,
                        # so the member-name rule admits it and its ``.disabled``
                        # name, and this write does not ask it.
                        content.seek(0)
                        await self.file_store.write_file(
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=rel_path,
                            content=content,
                            keep_version=False,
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
        existing = await self.uow.plugins.get_by_rel_path(server.id, rel_path)
        if existing is not None:
            raise PluginAlreadyExistsError(rel_path)
        return rel_path


@dataclass(frozen=True)
class RemovePlugin:
    """Remove an installed plugin (delete jar + DB record).

    Removing the last Geyser jar releases the server's ``bedrock_port`` (set back
    to NULL) in the same transaction.

    The jar goes first, then the row, so a removal never leaves a jar that no row
    describes. A store outage on the delete is read back, as a plugin change's is:
    a delete that landed finishes the removal, and one that did not, or whose
    read-back fails too, commits nothing, so the row stays, with its jar unless
    that delete landed after all, and a repeat converges. A failed commit after the
    delete leaves the row without its jar until a repeat, which finds the jar gone
    and deletes the row.
    """

    uow: UnitOfWork
    file_store: FileStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    finish: FinishOwedSteps | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
    ) -> None:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        await finish_first(
            self.uow, self.finish, community_id=community_id, server_id=server_id
        )
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)
                await refuse_owed_steps(self.uow, server)

                plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
                if plugin is None:
                    raise PluginNotFoundError(str(plugin_id.value))

                # The jar delete and the commit behind it rely on the lifecycle
                # lock.
                await lock.ensure_held()
                # The jar goes before the row (see the docstring).
                await self._delete_jar(community_id, server_id, plugin.rel_path)
                await self.uow.plugins.delete(plugin_id)
                if is_geyser_plugin(plugin):
                    await release_bedrock_port_if_no_geyser(
                        self.uow, server=server, now=self.clock.now()
                    )
                await self.uow.commit()

    async def _delete_jar(
        self, community_id: CommunityId, server_id: ServerId, rel_path: str
    ) -> None:
        try:
            await self.file_store.delete_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=rel_path,
                keep_version=False,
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


@dataclass(frozen=True)
class TogglePlugin:
    """Enable or disable a plugin, reconciling the working set to the new state.

    A server/both jar lives at the clean path when enabled and the ``.disabled``
    path when disabled; a client-only jar has no working-set file at all.

    Enabling a Geyser allocates the server's Bedrock port, as an install does; disabling
    it keeps the port.
    """

    uow: UnitOfWork
    file_store: FileStore
    cache: PluginCacheStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    finish: FinishOwedSteps | None = None
    bedrock_port_range: PortRange | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
        enable: bool,
    ) -> ServerPlugin:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        await finish_first(
            self.uow, self.finish, community_id=community_id, server_id=server_id
        )
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)
                await refuse_owed_steps(self.uow, server)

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
                if new_path != current_path:
                    plugin.previous = before_change(plugin, previous)
                await self.uow.plugins.update(plugin)
                await allocate_bedrock_port_if_geyser(
                    self.uow,
                    server=server,
                    plugin=plugin,
                    port_range=self.bedrock_port_range,
                    now=plugin.updated_at,
                )
                # The commit and the reconcile behind it rely on the lifecycle lock.
                await lock.ensure_held()
                await self.uow.commit()
                # After the commit, so a commit failure does not leave the file
                # diverged from the row; a failed reconcile puts the row back
                # unless it landed.
                async with owing_files(self.uow, plugin):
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

    The side (``server`` / ``client`` / ``both``) governs working-set presence: the
    server holds exactly the enabled jars with side in {``server``, ``both``}, so
    changing the side may materialize the jar from the content-addressed cache or
    remove its file. A jar to be removed that the cache does not hold whole for its
    row, read to its end and hashed, is stored there first, before the row changes,
    and written again if the cache holds the blob anyway, which restarts the blob's
    store time. A blob whose read fails part-way refuses the change, as a store
    outage does. After the commit, and before the file is removed, the cache is
    checked again the same way, and a blob the plugin-cache GC took in between is
    stored again from the file. A store that cannot take it undoes the change.

    A side that makes the server load a Geyser allocates its Bedrock port, as an install
    does; the ``client`` side keeps the port.
    """

    uow: UnitOfWork
    file_store: FileStore
    cache: PluginCacheStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    finish: FinishOwedSteps | None = None
    bedrock_port_range: PortRange | None = None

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

        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        await finish_first(
            self.uow, self.finish, community_id=community_id, server_id=server_id
        )
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                # Paper plugins are always server-side.
                if server.server_type is ServerType.PAPER and new_side != "server":
                    raise InvalidPluginSideError(
                        "paper servers only support server side"
                    )
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)
                await refuse_owed_steps(self.uow, server)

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

                if desired_path is None and current_path is not None:
                    await self._keep_jar(community_id, plugin, current_path)

                previous = dataclasses.replace(plugin)
                plugin.side = new_side
                plugin.rel_path = (
                    desired_path if desired_path is not None else clean_path
                )
                plugin.updated_at = self.clock.now()
                if desired_path != current_path:
                    plugin.previous = before_change(plugin, previous)
                await self.uow.plugins.update(plugin)
                await allocate_bedrock_port_if_geyser(
                    self.uow,
                    server=server,
                    plugin=plugin,
                    port_range=self.bedrock_port_range,
                    now=plugin.updated_at,
                )
                # The commit and the reconcile behind it rely on the lifecycle lock.
                await lock.ensure_held()
                await self.uow.commit()
                # After the commit, so a commit failure does not leave the file
                # diverged from the row; a failed reconcile puts the row back
                # unless it landed.
                async with owing_files(self.uow, plugin):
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

    async def _keep_jar(
        self, community_id: CommunityId, plugin: ServerPlugin, path: str
    ) -> None:
        """Store the jar at ``path`` in the cache, unless it holds the row's blob
        whole."""

        if plugin.sha256 is not None and await holds_intact_blob(
            self.cache, plugin.sha256
        ):
            return
        try:
            content = await self.file_store.read_file(
                community_id=community_id, server_id=plugin.server_id, rel_path=path
            )
        except ServerFileNotFoundError:
            return
        plugin.sha256 = await ingest_into_cache(self.cache, content, rewrite=True)
