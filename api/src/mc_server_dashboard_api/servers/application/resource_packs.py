"""Use cases for the resource pack library and its assignment to servers.

Resource packs are global (not community-scoped). Only the uploader or a platform
admin may delete one, and not while it is assigned to a server.

An assignment links a pack to a server: the row, and the ``server.properties``
keys ``resource-pack``, ``resource-pack-sha1``, ``require-resource-pack`` and
``resource-pack-prompt``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import BinaryIO

from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.files import refuse_full_temp_dir
from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.platform_properties import (
    pack_download_url,
    read_assigned_resource_pack,
    read_properties,
    refuse_platform_key_change,
)
from mc_server_dashboard_api.servers.application.resource_pack_zip import (
    validate_and_normalize,
)
from mc_server_dashboard_api.servers.application.spooled_upload import (
    hexdigest_off_loop,
    read_off_loop,
    size_of,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileTooLargeError,
    PermissionDeniedError,
    ResourcePackInUseError,
    ResourcePackNotFoundError,
    ServerFilesUnsettledError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackAssignment,
    ResourcePackId,
)
from mc_server_dashboard_api.servers.domain.resource_pack_store import (
    ByteStream,
    ResourcePackStore,
)
from mc_server_dashboard_api.servers.domain.server_properties import (
    RESOURCE_PACK_KEYS,
    ResourcePackProperties,
    apply_platform_properties,
    clear_resource_pack_properties,
    new_rcon_password,
    properties_fit,
    reads_properties_as_utf8,
    remove_keys,
    same_properties,
    set_resource_pack_properties,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.upload_filename import (
    is_valid_upload_filename,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)

logger = logging.getLogger(__name__)

MAX_RESOURCE_PACK_BYTES = 256 * 1024 * 1024

# The one platform-managed key ``set_resource_pack_properties`` leaves alone when
# the assignment carries no prompt; an assign then has to remove it explicitly, or
# a previous assignment's prompt outlives the row that justified it.
_RESOURCE_PACK_PROMPT_KEY = "resource-pack-prompt"


@dataclass(frozen=True)
class UploadResourcePack:
    """Upload a resource pack: validate, hash, store blob, persist metadata.

    ``content`` is the request's spooled upload, which the request owns. The
    validation, the hashes and the store each read it, or the pack the validation
    repacked into a temporary file, a chunk at a time, so what an upload holds in
    memory does not grow with the pack's size.
    """

    uow: UnitOfWork
    store: ResourcePackStore
    clock: Clock

    async def __call__(
        self,
        *,
        filename: str,
        display_name: str,
        content: BinaryIO,
        uploaded_by: uuid.UUID,
    ) -> ResourcePack:
        if not is_valid_upload_filename(filename):
            raise ValueError("filename cannot name a resource pack")
        if not filename.lower().endswith(".zip"):
            raise ValueError("filename must end with .zip")
        size = size_of(content)
        if size > MAX_RESOURCE_PACK_BYTES:
            raise FileTooLargeError(str(size))

        # The validation decompresses every member, nested packs too, so it runs
        # on the archive-validation pool: on the default executor a few such
        # uploads would starve everything else that runs there.
        # Its only writes are a nested or a repacked pack, to a temporary file.
        with refuse_full_temp_dir(
            "resource pack upload", "writing a nested or repacked pack"
        ):
            pack_file = await run_archive_validation(validate_and_normalize, content)
        try:
            return await self._store(pack_file, filename, display_name, uploaded_by)
        finally:
            if pack_file is not content:
                pack_file.close()

    async def _store(
        self,
        pack_file: BinaryIO,
        filename: str,
        display_name: str,
        uploaded_by: uuid.UUID,
    ) -> ResourcePack:
        sha1 = await hexdigest_off_loop(pack_file, "sha1")
        sha256 = await hexdigest_off_loop(pack_file, "sha256")
        now = self.clock.now()

        pack_id = ResourcePackId.new()
        pack = ResourcePack(
            id=pack_id,
            filename=filename,
            display_name=display_name,
            description=None,
            sha1_hash=sha1,
            sha256_hash=sha256,
            size_bytes=size_of(pack_file),
            uploaded_by=uploaded_by,
            created_at=now,
            updated_at=now,
        )

        # Blob first, row second: a store outage raises out of here with no row
        # inserted. At worst the failed attempt leaves a blob under its own id
        # that no row names, which the resource-pack GC reclaims.
        await self.store.put(pack_id, filename, read_off_loop(pack_file))

        async with self.uow:
            await self.uow.resource_packs.add(pack)
            await self.uow.commit()

        return pack


@dataclass(frozen=True)
class ListResourcePacks:
    """Return all resource packs ordered by display_name."""

    uow: UnitOfWork

    async def __call__(self) -> list[ResourcePack]:
        async with self.uow:
            return await self.uow.resource_packs.list_all()


@dataclass(frozen=True)
class DeleteResourcePack:
    """Delete a resource pack after ownership and in-use validation."""

    uow: UnitOfWork
    store: ResourcePackStore

    async def __call__(
        self,
        *,
        resource_pack_id: ResourcePackId,
        caller_id: uuid.UUID,
        is_platform_admin: bool,
    ) -> None:
        async with self.uow:
            pack = await self.uow.resource_packs.get_by_id(resource_pack_id)
            if pack is None:
                raise ResourcePackNotFoundError(str(resource_pack_id.value))

            # Only the uploader or a platform admin may delete.
            if pack.uploaded_by != caller_id and not is_platform_admin:
                raise PermissionDeniedError(str(resource_pack_id.value))

            assignments = await self.uow.resource_packs.list_assignments_for_pack(
                resource_pack_id
            )
            if assignments:
                raise ResourcePackInUseError(str(resource_pack_id.value))

            # Commit the DB delete first: an orphaned blob on later failure is
            # benign, but destroyed bytes with a surviving row strand a
            # still-referenced pack.
            await self.uow.resource_packs.delete(resource_pack_id)
            await self.uow.commit()

        # Best-effort: the row is already gone, so a failure here leaves a blob
        # no row names, which the resource-pack GC reclaims. A store outage is
        # logged, not raised: the delete the caller asked for has happened, and a
        # retry would find no row to act on.
        try:
            await self.store.delete(resource_pack_id)
        except Exception:
            logger.warning(
                "blob delete failed for resource pack %s; orphaned",
                resource_pack_id.value,
                exc_info=True,
            )


@dataclass(frozen=True)
class DownloadResourcePack:
    """Open a byte stream for a resource pack.

    Returns ``(stream, pack, size_bytes)`` so the edge can declare a
    ``Content-Length``. The size is read from the blob store, never from
    ``ResourcePack.size_bytes``: the declared length must equal the streamed byte
    count exactly, and only the store knows what it is about to stream.

    ``expected_filename`` is the filename a caller addressed the pack by (the
    public route's path segment); a mismatch is reported as a missing pack.
    """

    uow: UnitOfWork
    store: ResourcePackStore

    async def __call__(
        self,
        *,
        resource_pack_id: ResourcePackId,
        expected_filename: str | None = None,
    ) -> tuple[ByteStream, ResourcePack, int]:
        async with self.uow:
            pack = await self.uow.resource_packs.get_by_id(resource_pack_id)
        if pack is None:
            raise ResourcePackNotFoundError(str(resource_pack_id.value))
        # Match the filename off the row already read, before any store round
        # trip: the public route is unauthenticated, so a wrong filename must not
        # cost a storage request.
        if expected_filename is not None and expected_filename != pack.filename:
            raise ResourcePackNotFoundError(str(resource_pack_id.value))
        # Size first: ``open`` is an async-generator factory that touches storage
        # only on first iteration, so opening first would leave the stream
        # unconsumed should ``size`` raise.
        size_bytes = await self.store.size(resource_pack_id, pack.filename)
        stream = self.store.open(resource_pack_id, pack.filename)
        return stream, pack, size_bytes


async def _load_quiescent_server(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> Server:
    """Return the server, validating it exists, is in community, and is quiescent.

    At rest and released: a stop that still holds its Worker would
    publish its final snapshot over the ``server.properties`` rewrite.
    """

    server = await load_server(uow, community_id, server_id)
    if not server.is_quiescent():
        raise server.not_quiescent_error(ServerFilesUnsettledError)
    return server


async def _refuse_unstartable_properties(content: bytes, server: Server) -> None:
    """Refuse the ``server.properties`` ``content`` an assign or an unassign
    would write, when it is past 4 MiB, the most the Worker reads at start, as
    written or once the server's next start has written its seed over it
    (:func:`properties_fit`).

    :class:`FileTooLargeError`, before the assignment row or the file changes.
    The measure parses the whole file, which takes seconds at 4 MiB of short
    lines, so it runs on a thread.
    """

    if not await asyncio.to_thread(properties_fit, content, game_port=server.game_port):
        raise FileTooLargeError(str(server.id.value))


async def _refuse_misread_pack_keys(
    current: bytes,
    content: bytes,
    server: Server,
    *,
    previous: ResourcePackProperties | None,
    assigned: ResourcePackProperties | None,
) -> None:
    """Refuse the ``server.properties`` ``content`` an assign or an unassign
    leaves in place of ``current``, when a Java the server may run on would
    read a resource-pack key otherwise than ``content`` writes it, or read
    another platform-managed key otherwise than in ``current``.

    Java 7 and 8 read some crafted lines otherwise than later Javas do. A
    server with no port starts on the file as written, and a start of a server
    with a port drops the pack lines only as Java 9 and later read them, so a
    pack line placed or cleared as those read the file could leave a server up
    to Minecraft 1.16 with another pack. The file is read as the files guard
    reads a write (:func:`refuse_platform_key_change`): ``current`` with the
    next start's seed beginning with the lines of *previous*, the pack assigned
    before the door, and ``content`` with those of *assigned*, the pack it
    leaves assigned, each ``None`` for no pack. Each Java must also read the
    pack keys as ``content`` writes them. :class:`PlatformManagedKeyError`,
    before the assignment row or the file changes.
    """

    await refuse_platform_key_change(
        current,
        content,
        at_rest=True,
        seeded=server.game_port is not None,
        written=RESOURCE_PACK_KEYS,
        current_pack=previous,
        incoming_pack=assigned,
        as_written=True,
    )


@dataclass(frozen=True)
class AssignResourcePack:
    """Assign a resource pack to a server that is at rest and released.

    The file is written after the assignment commits. The INSERT's flush is where
    a pack deleted since the pre-read is refused, so losing that race leaves the
    file untouched. From the flush on, the INSERT's foreign-key check holds the
    pack row, so a concurrent delete waits for the commit and then finds the pack
    in use.

    A failed write surfaces as :class:`WorkingSetSeedFailedError`, whatever the
    storage layer raised. The assignment stands by then. A store outage does not
    say whether the write landed (the :class:`FileStore` port), so the file may
    carry the pack keys or still hold what it held, a previous pack's keys
    included. Either way the row names this pack: an unassign clears the file's
    pack keys, assigning again writes them, and the next start of a server with
    a game port writes them over the file's (:func:`start_properties_seed`).

    A server with no ``server.properties`` gets the whole platform half written,
    pack keys included: a file with only the pack keys would have no
    ``rcon.password`` for the Worker to reach the server with and no
    ``server-port``. In an existing file only the pack keys change.

    A file the pack keys, or the server's next start, would take past 4 MiB is
    :class:`FileTooLargeError`, before the assignment commits. A file in which a
    Java the server may run on would read a pack key otherwise than it is written,
    or another platform-managed key otherwise than before, is
    :class:`PlatformManagedKeyError`, also before the assignment commits.
    """

    uow: UnitOfWork
    file_store: FileStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    # Fills in ``rcon.password`` when there is no file. Injected so tests are
    # deterministic.
    token_generator: Callable[[], str] = field(default=new_rcon_password)

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        resource_pack_id: ResourcePackId,
        require_resource_pack: bool,
        resource_pack_prompt: str | None,
        assigned_by: uuid.UUID,
        public_base_url: str,
    ) -> tuple[ResourcePackAssignment, ResourcePack]:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load_quiescent_server(self.uow, community_id, server_id)

                pack = await self.uow.resource_packs.get_by_id(resource_pack_id)
                if pack is None:
                    raise ResourcePackNotFoundError(str(resource_pack_id.value))
                # The pack a start seeds until this assign commits.
                previous = await read_assigned_resource_pack(
                    self.uow, server_id=server_id, public_base_url=public_base_url
                )

            props = await read_properties(
                self.file_store, community_id=community_id, server_id=server_id
            )

            url = pack_download_url(public_base_url, pack.id, pack.filename)
            # The pack values come from THIS call's arguments, never from the
            # assignment row: the row is upserted below, so reading it here would
            # give the previous assignment.
            assigned = ResourcePackProperties(
                url=url,
                sha1=pack.sha1_hash,
                require=require_resource_pack,
                prompt=resource_pack_prompt,
            )
            if props is None:
                new_props = apply_platform_properties(
                    b"",
                    game_port=server.game_port,
                    rcon_password=self.token_generator(),
                    resource_pack=assigned,
                )
            else:
                new_props = set_resource_pack_properties(
                    props,
                    url=url,
                    sha1=pack.sha1_hash,
                    require=require_resource_pack,
                    prompt=resource_pack_prompt,
                )
                if resource_pack_prompt is None:
                    # The row says "no prompt", so the file must not keep a
                    # previous assignment's prompt line.
                    new_props = remove_keys(new_props, {_RESOURCE_PACK_PROMPT_KEY})
            # The server must still be able to start on the file.
            await _refuse_unstartable_properties(new_props, server)
            if props is not None:
                # A file written from scratch holds no line but the platform's, so
                # only an existing one is judged.
                await _refuse_misread_pack_keys(
                    props, new_props, server, previous=previous, assigned=assigned
                )

            now = self.clock.now()
            assignment = ResourcePackAssignment(
                server_id=server_id,
                resource_pack_id=resource_pack_id,
                require_resource_pack=require_resource_pack,
                resource_pack_prompt=resource_pack_prompt,
                assigned_by=assigned_by,
                created_at=now,
                updated_at=now,
            )

            async with self.uow:
                # Upsert: delete existing, then add new.
                await self.uow.resource_packs.delete_assignment(server_id)
                # Flushes the INSERT, so a pack deleted since the pre-read is
                # refused here -- before the file names it.
                await self.uow.resource_packs.add_assignment(assignment)
                # The commit and the write right behind it rely on the lifecycle
                # lock.
                await lock.ensure_held()
                # The row commits before the file names the pack.
                await self.uow.commit()
            try:
                # server.properties: a fixed root name the member-name rule admits,
                # so this write does not ask it.
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path="server.properties",
                    content=new_props,
                )
            except Exception as exc:
                raise WorkingSetSeedFailedError(str(server_id.value)) from exc

        return assignment, pack


@dataclass(frozen=True)
class UnassignResourcePack:
    """Remove the resource pack assignment from a server at rest and released.

    A server with no ``server.properties`` has no pack keys to clear, so only the
    row goes: clearing from empty would publish a file whose platform half is
    missing altogether.

    A cleared file that is past 4 MiB, or that the server's next start would take
    past it, is :class:`FileTooLargeError`, before the file or the row changes. A
    file the server reads the same once cleared, as one with no pack key does, is
    not written, so it is not measured either: only the row goes, whatever the
    file's size.

    Written or not, a file in which a Java the server may run on would still
    read a pack key, or would read another platform-managed key otherwise than
    before, is :class:`PlatformManagedKeyError`, before the file or the row
    changes.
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
    ) -> None:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load_quiescent_server(self.uow, community_id, server_id)

                assignment = await self.uow.resource_packs.get_assignment_by_server(
                    server_id
                )
                if assignment is None:
                    raise ResourcePackNotFoundError(str(server_id.value))
                # The pack a start seeds until this unassign commits.
                previous = await read_assigned_resource_pack(
                    self.uow, server_id=server_id, public_base_url=self.public_base_url
                )

            props = await read_properties(
                self.file_store, community_id=community_id, server_id=server_id
            )
            cleared: bytes | None = None
            if props is not None:
                cleared = clear_resource_pack_properties(props)
                if await asyncio.to_thread(
                    same_properties,
                    props,
                    cleared,
                    utf8=reads_properties_as_utf8(server.mc_version),
                ):
                    # Nothing to clear: the file stays as it is, however large,
                    # so the assignment can go.
                    cleared = None
                else:
                    # The server must still be able to start on the file.
                    await _refuse_unstartable_properties(cleared, server)
                # No Java may read a pack once the assignment goes, whether the
                # clear writes the file or leaves it as it is.
                await _refuse_misread_pack_keys(
                    props,
                    props if cleared is None else cleared,
                    server,
                    previous=previous,
                    assigned=None,
                )
            # The rewrite and the row delete behind it rely on the lifecycle lock.
            await lock.ensure_held()
            if cleared is not None:
                # server.properties: a fixed root name the member-name rule admits, so
                # this write does not ask it.
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path="server.properties",
                    content=cleared,
                )

            async with self.uow:
                await self.uow.resource_packs.delete_assignment(server_id)
                await self.uow.commit()


@dataclass(frozen=True)
class GetResourcePackAssignment:
    """Return the resource pack assignment for a server, or None."""

    uow: UnitOfWork

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
    ) -> tuple[ResourcePackAssignment, ResourcePack] | None:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)

            assignment = await self.uow.resource_packs.get_assignment_by_server(
                server_id
            )
            if assignment is None:
                return None

            pack = await self.uow.resource_packs.get_by_id(assignment.resource_pack_id)
            if pack is None:
                return None

            return assignment, pack
