"""Create a server from a Modrinth modpack, a ``.mrpack``.

:class:`CreateServerFromModpack` reads the pack's index (:mod:`.mrpack`),
fetches its files and composes :class:`CreateServer`, as :class:`ImportServer`
does. The pack is uploaded, or fetched from the catalog for a version the user
picked there (:class:`SearchModpacks`, :class:`GetModpackProject`); from then
on both take the same steps. Everything that can refuse the pack runs before
the server row is created, so a refused pack leaves no server. After the row,
the one failure is :class:`WorkingSetSeedFailedError`, as for an import.

The pack's files come from three places. Where two give one path the later
wins: ``files`` of the index, then ``overrides/``, then ``server-overrides/``.
A jar directly in the content directory becomes a plugin row, wherever it came
from; everything else is a plain file of the working set. Each file of the
index and each override jar is looked up on the catalog by its SHA-512, in
bulk, 100 a request. The projects of the files found are then looked up in bulk
too, 100 a request, and with them, for each jar found that becomes a plugin row,
the projects its version requires or marks incompatible.

A file is client-only when the pack's ``env`` or the catalog's project marks it
unsupported on a server. A client-only jar is a row with ``side = client``,
fetched and cached but not placed in the working set; a client-only file that is
not a jar is not fetched. The pack's loader build is not applied: the server runs
the build the platform resolves. Files are downloaded from ``cdn.modrinth.com``
only.

The rows commit last, minutes after the first jar is cached, and the
plugin-cache GC reclaims a blob no row names once it is an hour old. So each
jar is written to the cache even when it is there, which restarts its age, and
the fetch and the publish together are bounded at 45 minutes. A GC pass that
judged a blob before that write can still delete it, so once the rows have
committed each blob is checked, and a gone one is stored again before the
creation ends.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, BinaryIO

from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.catalog import (
    _download_sha512_content,
    _read_cached,
    _resolve_sha512_content,
    side_from_modrinth,
)
from mc_server_dashboard_api.servers.application.export_import import (
    _refuse_a_costly_directory,
    _refuse_oversized_properties,
    add_plugin_rows,
    publish_working_set,
    refuse_file_and_directory,
    refuse_unpublishable_path,
)
from mc_server_dashboard_api.servers.application.files import (
    MAX_ARCHIVE_ENTRIES,
    MAX_EDIT_BYTES,
    MAX_UPLOAD_BYTES,
    ArchiveSpill,
    SpilledMember,
    refuse_full_temp_dir,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.mrpack import (
    INDEX_FILENAME,
    LOADER_SERVER_TYPES,
    MAX_INDEX_BYTES,
    MAX_INDEX_FILES,
    MrpackFile,
    MrpackIndex,
    download_url,
    override_path,
    parse_index,
    read_index,
)
from mc_server_dashboard_api.servers.application.plugin_cache import (
    holds_blob,
    ingest_into_cache,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    ParsedManifest,
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.application.plugins import MAX_PLUGIN_BYTES
from mc_server_dashboard_api.servers.application.spooled_upload import (
    hexdigest_off_loop,
    size_of,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFile,
    CatalogFileMatch,
    CatalogProject,
    CatalogProvider,
    CatalogSearchResponse,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.display_name import (
    fitted_display_name,
    fitted_label,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    FileTooLargeError,
    InvalidFilePathError,
    ModpackTooLargeError,
    PluginCacheBlobNotFoundError,
    ServerNameAlreadyExistsError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.lifecycle_lock import HeldLifecycleLock
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CONFIG_KEY,
    memory_limit_from_config,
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
    modrinth_loader_for_server_type,
    sanitize_plugin_filename,
    strip_disabled_suffix,
    working_set_present,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.server_properties import (
    with_new_server_defaults,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerName,
)

# The most a pack's archive may unpack to. A real pack can unpack to more than
# the 512 MiB the files upload's extract keeps: the largest measured, to 602 MiB.
MAX_MODPACK_UNPACKED_BYTES = 1024 * 1024 * 1024

# The most a creation downloads. The most measured in a real pack is 1.14 GiB.
MAX_MODPACK_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024

# The fetch and the publish together, inside the plugin-cache GC's hour.
MODPACK_TIME_LIMIT_SECONDS = 45 * 60

_PROPERTIES = "server.properties"
# The pack's ``eula.txt`` is not written, as accepting the EULA stays the user's
# act (``accept_eula``), nor its index.
_EULA = "eula.txt"
_NOT_WRITTEN = (_EULA, INDEX_FILENAME)

_JAR_SUFFIXES = (".jar", ".jar.disabled")
_PACK_SUFFIX = ".mrpack"
_STORED_DEPENDENCY_TYPES = ("required", "incompatible")
_HASH_CHUNK_BYTES = 1024 * 1024

# What a WARNING about a full temporary directory calls this creation.
_CREATION = "creation from a modpack"


@dataclass(frozen=True)
class ModpackCreation:
    """A server created from a pack, and what the creation did.

    ``loader`` and ``loader_version`` are what the pack's index asked for.
    ``mods`` counts the plugin rows made and ``client_only`` those of them not
    deployed; ``files`` counts the other files written and ``skipped`` the
    client-only files not fetched.
    """

    server: Server
    name: str
    version_id: str
    loader: str
    loader_version: str
    mods: int
    client_only: int
    files: int
    skipped: int


@dataclass
class _Jar:
    """A jar of the pack that becomes a plugin row.

    It downloads from ``entry`` or is the override ``member``. The fetch fills
    in the rest.
    """

    path: str
    filename: str
    enabled: bool
    entry: MrpackFile | None = None
    member: SpilledMember | None = None
    sha512: str = ""
    sha256: str = ""
    size: int = 0
    manifest: ParsedManifest = field(default_factory=ParsedManifest.empty)
    side: PluginSide = "both"


@dataclass(frozen=True)
class CreateServerFromModpack:
    """Create a fresh server from a ``.mrpack`` (server:create): an uploaded
    one, or a version's on the catalog (:meth:`from_catalog`).

    In order, each step before the row:

    1. The name and the memory limit are checked as create checks them, and
       the name must be free in the community, so a taken name costs no
       download.
    2. The index is read, at most :data:`~.mrpack.MAX_INDEX_BYTES`, and
       checked; its loader is mapped to a server type, whose version is
       checked as create checks it.
    3. Every file must have an HTTPS URL on ``cdn.modrinth.com``.
    4. The archive is unpacked into an :class:`ArchiveSpill` through the
       hardened extraction (zip-slip, symlink, size and member caps, and the
       zip directory judged before the archive is opened), and every
       path the pack writes is checked as the import checks its members, plus
       the format's own rule and no path at or below a jar's name in the
       content directory. A root ``server.properties`` over
       :data:`MAX_EDIT_BYTES`, and a jar of the overrides over the plugin
       upload's cap, are :class:`FileTooLargeError`.
    5. The catalog is asked about every file by SHA-512, then about the
       projects found and, for the jars found that become rows, the projects
       their versions require or mark incompatible: two bulk lookups.
    6. Each file is fetched and checked against its SHA-512, one at a time. A
       jar is written to the plugin cache, and its manifest read; any other
       file is added to the spill.
    7. The pack's ``server.properties``, with the keys the publish writes and
       once the server's first start has written its seed over it, must stay
       at most 4 MiB, as the import's must, or it is :class:`FileTooLargeError`.

    A download or an unpacking that fills the temporary directory is
    :class:`InsufficientStorageError`, as the import's is.

    Then :class:`CreateServer` creates the row, with ``new_server_defaults``,
    publishes the working set in ``populate`` and adds the plugin rows in
    ``add_plugin_rows``, as the import does. The pack's ``server.properties``
    has its ``server-port``, ``enable-rcon`` and ``rcon.port`` replaced with the
    server's and its resource-pack keys cleared; an ``rcon.password`` it sets
    stays in the file until the server's first start writes a fresh one. It gets
    ``sync-chunk-writes=false``, as any new server's does, unless it sets the key. Its
    ``eula.txt`` and ``modrinth.index.json`` are not written.

    The caps are fields so that a test can trip each with a small pack.
    """

    create_server: CreateServer
    file_store: FileStore
    catalog: CatalogProvider
    cache: PluginCacheStore
    bedrock_port_range: PortRange | None = None
    max_upload_bytes: int = MAX_UPLOAD_BYTES
    max_entries: int = MAX_ARCHIVE_ENTRIES
    max_unpacked_bytes: int = MAX_MODPACK_UNPACKED_BYTES
    max_index_bytes: int = MAX_INDEX_BYTES
    max_files: int = MAX_INDEX_FILES
    max_download_bytes: int = MAX_MODPACK_DOWNLOAD_BYTES
    max_jar_bytes: int = MAX_PLUGIN_BYTES
    time_limit_seconds: float = MODPACK_TIME_LIMIT_SECONDS

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        name: str,
        content: BinaryIO,
        accept_eula: bool = False,
        memory_limit_mb: int | None = None,
        installed_by: uuid.UUID | None = None,
    ) -> ModpackCreation:
        config = await self._checked_config(community_id, name, memory_limit_mb)
        return await self._create_from_pack(
            community_id=community_id,
            name=name,
            config=config,
            content=content,
            accept_eula=accept_eula,
            installed_by=installed_by,
        )

    async def from_catalog(
        self,
        *,
        community_id: CommunityId,
        name: str,
        project_id: str,
        version_id: str,
        accept_eula: bool = False,
        memory_limit_mb: int | None = None,
        installed_by: uuid.UUID | None = None,
    ) -> ModpackCreation:
        """Create a server from the ``.mrpack`` of a version on the catalog.

        After the name and the memory limit, the version is found among the
        project's, and its ``.mrpack`` taken: the primary file if it is one,
        else the first. No such version or file is
        :class:`CatalogProjectNotFoundError`. The file's URL must be one a
        pack's file may be fetched from, and it is downloaded to a temporary
        file with every check a pack's file has, :attr:`max_upload_bytes` at
        most, as an upload is; its SHA-512 must be the catalog's. Then it is
        an uploaded pack.
        """

        config = await self._checked_config(community_id, name, memory_limit_mb)
        file = await self._pack_file(project_id, version_id)
        url = download_url((file.url,))
        with await self._downloaded_pack(file, url) as content:
            return await self._create_from_pack(
                community_id=community_id,
                name=name,
                config=config,
                content=content,
                accept_eula=accept_eula,
                installed_by=installed_by,
            )

    async def _downloaded_pack(self, file: CatalogFile, url: str) -> BinaryIO:
        """``file``, downloaded from ``url`` to a temporary file and checked."""

        content = tempfile.TemporaryFile()
        try:
            with refuse_full_temp_dir(_CREATION, "downloading the pack"):
                try:
                    await self.catalog.download_file_to(
                        url, content, max_bytes=self.max_upload_bytes
                    )
                except CatalogProjectNotFoundError as exc:
                    # The CDN answered 404: the catalog names a file it does not hold.
                    raise CatalogUpstreamFailedError(str(exc)) from exc
                digest = await hexdigest_off_loop(content, "sha512")
            if digest != file.sha512:
                raise CatalogChecksumMismatchError(file.filename)
        except BaseException:
            # The close flushes what is still buffered, and on a full disk fails as
            # the write did.
            with suppress(OSError):
                content.close()
            raise
        return content

    async def _checked_config(
        self, community_id: CommunityId, name: str, memory_limit_mb: int | None
    ) -> dict[str, Any]:
        """The new server's config, once its name and memory limit are checked
        as create checks them, and its name is free in the community."""

        server_name = ServerName(name)
        config: dict[str, Any] = (
            {}
            if memory_limit_mb is None
            else {MEMORY_LIMIT_CONFIG_KEY: memory_limit_mb}
        )
        memory_limit_from_config(
            config, ceiling_mb=self.create_server.max_memory_limit_mb
        )
        uow = self.create_server.uow
        async with uow:
            taken = await uow.servers.get_by_community_and_name(
                community_id, server_name
            )
        if taken is not None:
            raise ServerNameAlreadyExistsError(name)
        return config

    async def _pack_file(self, project_id: str, version_id: str) -> CatalogFile:
        versions = await self.catalog.list_versions(project_id)
        version = next((v for v in versions if v.version_id == version_id), None)
        packs = [
            file
            for file in ([] if version is None else version.files)
            if file.filename.lower().endswith(_PACK_SUFFIX)
        ]
        if not packs:
            raise CatalogProjectNotFoundError(
                f"no {_PACK_SUFFIX} in version {version_id} of {project_id}"
            )
        return next((file for file in packs if file.primary), packs[0])

    async def _create_from_pack(
        self,
        *,
        community_id: CommunityId,
        name: str,
        config: dict[str, Any],
        content: BinaryIO,
        accept_eula: bool,
        installed_by: uuid.UUID | None,
    ) -> ModpackCreation:
        size = size_of(content)
        if size > self.max_upload_bytes:
            raise FileTooLargeError(str(size))

        # The zip directory is judged before the archive is opened, as the
        # import judges it.
        await run_archive_validation(
            _refuse_a_costly_directory, content, max_entries=self.max_entries
        )
        raw = await run_archive_validation(
            read_index, content, max_bytes=self.max_index_bytes
        )
        index = await run_archive_validation(parse_index, raw, max_files=self.max_files)
        await self.create_server.version_validator.validate(
            server_type=index.server_type.value, version=index.minecraft
        )
        urls = {file.path: download_url(file.urls) for file in index.files}
        with ArchiveSpill() as spill:
            with refuse_full_temp_dir(_CREATION, "spilling the archive's members"):
                await run_archive_validation(
                    spill.fill,
                    "modpack.zip",  # route to the zip branch
                    content,
                    max_bytes=self.max_unpacked_bytes,
                    max_entries=self.max_entries,
                )
            return await self._create_from(
                community_id=community_id,
                name=name,
                config=config,
                accept_eula=accept_eula,
                installed_by=installed_by,
                index=index,
                urls=urls,
                spill=spill,
            )

    async def _create_from(
        self,
        *,
        community_id: CommunityId,
        name: str,
        config: dict[str, Any],
        accept_eula: bool,
        installed_by: uuid.UUID | None,
        index: MrpackIndex,
        urls: dict[str, str],
        spill: ArchiveSpill,
    ) -> ModpackCreation:
        content_dir = content_dir_for_server_type(index.server_type)
        loader = modrinth_loader_for_server_type(index.server_type)
        sources = self._final_sources(index, spill)
        for path, source in sources.items():
            refuse_unpublishable_path(self.file_store, path)
            _refuse_at_a_jar(content_dir, path)
            size = source.size
            if path == _PROPERTIES and size > MAX_EDIT_BYTES:
                raise FileTooLargeError(str(size))
        # The seed writes ``eula.txt`` with ``accept_eula``, so nothing of the
        # pack may be below it either.
        refuse_file_and_directory({*sources, _EULA})
        jars = {
            path: _jar(content_dir, path, source)
            for path, source in sources.items()
            if _is_jar(content_dir, path)
        }
        for jar in jars.values():
            if jar.member is None:
                continue
            # A jar is read whole to ingest it, so an override jar has the
            # plugin upload's cap, as a download has the catalog's.
            if jar.member.size > self.max_jar_bytes:
                raise FileTooLargeError(jar.path)
            jar.sha512 = await asyncio.to_thread(_sha512, spill, jar.member)

        # A file an override replaces, or one never written, is not fetched.
        downloads = [
            file
            for file in index.files
            if sources.get(file.path) is file and file.path not in _NOT_WRITTEN
        ]
        matches = await self.catalog.versions_by_sha512(
            sorted(
                {file.sha512 for file in downloads} | {j.sha512 for j in jars.values()}
            )
        )
        project_ids = {match.project_id for match in matches.values()} | {
            dep.project_id
            for jar in jars.values()
            if (match := matches.get(jar.sha512)) is not None
            for dep in match.version.dependencies
            if dep.dependency_type in _STORED_DEPENDENCY_TYPES and dep.project_id
        }
        projects = (
            await self.catalog.get_projects(sorted(project_ids)) if project_ids else {}
        )

        def project_of(sha512: str) -> CatalogProject | None:
            match = matches.get(sha512)
            return None if match is None else projects.get(match.project_id)

        skipped = {
            file.path
            for file in downloads
            if file.path not in jars
            and _side(project_of(file.sha512), file) == "client"
        }
        fetched = [file for file in downloads if file.path not in skipped]
        deadline = time.monotonic() + self.time_limit_seconds
        written = await self._fetch(
            fetched,
            listed=set(matches),
            urls=urls,
            jars=jars,
            loader=loader,
            spill=spill,
            deadline=deadline,
        )
        for jar in jars.values():
            jar.side = _side(project_of(jar.sha512), jar.entry) or jar.manifest.side

        writes: list[tuple[str, SpilledMember | str]] = []
        for path, source in sources.items():
            if path in _NOT_WRITTEN:
                continue
            row_jar = jars.get(path)
            if row_jar is None:
                member = (
                    source if isinstance(source, SpilledMember) else written.get(path)
                )
                if member is not None:
                    writes.append((path, member))
            elif working_set_present(enabled=True, side=row_jar.side):
                writes.append((path, row_jar.member or row_jar.sha256))
        with refuse_full_temp_dir(_CREATION, "spilling the pack's server.properties"):
            writes = await run_archive_validation(_with_defaults, spill, writes)
        # The keys the publish writes, and the server's first start, must not
        # take the pack's server.properties past 4 MiB, judged before the row, as
        # the import judges it, with the password it gets.
        rcon_password = self.create_server.token_generator()
        await run_archive_validation(
            _refuse_oversized_properties,
            spill,
            [
                (path, source)
                for path, source in writes
                if isinstance(source, SpilledMember)
            ],
            port_range=self.create_server.port_range,
            rcon_password=rcon_password,
        )

        async def populate(server: Server, lock: HeldLifecycleLock) -> None:
            await publish_working_set(
                file_store=self.file_store,
                community_id=community_id,
                server_id=server.id,
                game_port=server.game_port,
                files=self._files(writes, spill=spill, deadline=deadline),
                rcon_password=lambda: rcon_password,
                lock=lock,
            )

        async def add_rows(server: Server, lock: HeldLifecycleLock) -> Server:
            if not jars:
                return server
            if time.monotonic() > deadline:
                raise WorkingSetSeedFailedError(str(server.id.value))
            now = self.create_server.clock.now()
            rows = [
                _row(
                    jar,
                    server=server,
                    match=matches.get(jar.sha512),
                    projects=projects,
                    installed_by=installed_by,
                    now=now,
                )
                for jar in jars.values()
            ]
            server = await add_plugin_rows(
                self.create_server.uow,
                server=server,
                plugins=rows,
                port_range=self.bedrock_port_range,
                now=now,
                lock=lock,
            )
            try:
                await self._store_again_if_gone(jars, urls=urls, spill=spill)
            except Exception as exc:
                raise WorkingSetSeedFailedError(str(server.id.value)) from exc
            return server

        # A limit passed during the last download stops the creation here, so
        # it leaves no row, as one passed in an earlier download does.
        if time.monotonic() > deadline:
            raise CatalogUpstreamFailedError("the fetch ran out of time")
        server = await self.create_server(
            community_id=community_id,
            name=name,
            mc_edition="java",
            mc_version=index.minecraft,
            server_type=index.server_type.value,
            config=config,
            accept_eula=accept_eula,
            new_server_defaults=True,
            populate=populate,
            add_plugin_rows=add_rows,
        )
        return ModpackCreation(
            server=server,
            name=index.name,
            version_id=index.version_id,
            loader=index.loader,
            loader_version=index.loader_version,
            mods=len(jars),
            client_only=sum(1 for jar in jars.values() if jar.side == "client"),
            files=sum(1 for path, _ in writes if path not in jars),
            skipped=len(skipped),
        )

    @staticmethod
    def _final_sources(
        index: MrpackIndex, spill: ArchiveSpill
    ) -> dict[str, MrpackFile | SpilledMember]:
        """What lands at each path: a file of the index, or an override member,
        the later of ``files``, ``overrides/`` and ``server-overrides/`` winning."""

        landings = sorted(
            (
                (landing, member)
                for member in spill.members
                if (landing := override_path(member.path)) is not None
            ),
            key=lambda item: item[0][0],
        )
        sources: dict[str, MrpackFile | SpilledMember] = {
            file.path: file for file in index.files
        }
        for (_rank, path), member in landings:
            sources[path] = member
        return sources

    async def _fetch(
        self,
        files: list[MrpackFile],
        *,
        listed: set[str],
        urls: dict[str, str],
        jars: dict[str, _Jar],
        loader: str,
        spill: ArchiveSpill,
        deadline: float,
    ) -> dict[str, SpilledMember]:
        """Fetch ``files`` and ingest the override jars, before the row.

        A jar is written to the cache and its manifest read; any other file is
        added to ``spill``, and returned by its path. Each download is checked
        against its SHA-512, and the bytes received are counted against
        :attr:`max_download_bytes`, as their declared sizes are first. A jar is taken
        from the cache only if Modrinth lists its SHA-512, one of ``listed``: another
        may be a community's own upload, which knowing its hash gives no right to.
        """

        if sum(file.size for file in files) > self.max_download_bytes:
            raise ModpackTooLargeError("declared sizes")
        received = 0
        written: dict[str, SpilledMember] = {}
        for file in files:
            if time.monotonic() > deadline:
                raise CatalogUpstreamFailedError("the fetch ran out of time")
            jar = jars.get(file.path)
            try:
                if jar is not None:
                    source = CatalogFile(
                        url=urls[file.path],
                        filename=jar.filename,
                        size=file.size,
                        sha512=file.sha512,
                        primary=True,
                    )
                    if file.sha512 in listed:
                        content, jar.sha256 = await _resolve_sha512_content(
                            uow=self.create_server.uow,
                            catalog=self.catalog,
                            cache=self.cache,
                            file=source,
                            rewrite=True,
                        )
                    else:
                        content, jar.sha256 = await _download_sha512_content(
                            catalog=self.catalog,
                            cache=self.cache,
                            file=source,
                            rewrite=True,
                        )
                else:
                    content = await self.catalog.download_file(urls[file.path])
                    digest = await asyncio.to_thread(hashlib.sha512, content)
                    if digest.hexdigest() != file.sha512:
                        raise CatalogChecksumMismatchError(file.path)
            except CatalogProjectNotFoundError as exc:
                # The CDN answered 404: the pack names a file it does not hold.
                raise CatalogUpstreamFailedError(str(exc)) from exc
            except FileTooLargeError as exc:
                raise ModpackTooLargeError(file.path) from exc
            received += len(content)
            if received > self.max_download_bytes:
                raise ModpackTooLargeError("downloaded bytes")
            if jar is not None:
                await self._ingested(jar, content, loader=loader)
            elif file.path == _PROPERTIES and len(content) > MAX_EDIT_BYTES:
                raise FileTooLargeError(str(len(content)))
            else:
                with refuse_full_temp_dir(_CREATION, "spilling a downloaded file"):
                    written[file.path] = await asyncio.to_thread(
                        spill.add, file.path, content
                    )
        for jar in jars.values():
            if jar.member is None:
                continue
            if time.monotonic() > deadline:
                raise CatalogUpstreamFailedError("the fetch ran out of time")
            content = await asyncio.to_thread(spill.read, jar.member)
            jar.sha256 = await ingest_into_cache(self.cache, content, rewrite=True)
            await self._ingested(jar, content, loader=loader)
        return written

    async def _store_again_if_gone(
        self, jars: dict[str, _Jar], *, urls: dict[str, str], spill: ArchiveSpill
    ) -> None:
        """Store again each jar whose blob the cache no longer holds.

        The committed rows keep their blobs from the plugin-cache GC, which re-reads
        the rows before each delete, but a pass that made that read, and the one of
        the blob's store time, before the fetch wrote the blob can still delete it.
        A client-only jar has no other copy. So once the rows have committed each
        blob is checked, and a gone one is stored again: an override jar from the
        pack, a download fetched again. A failure leaves the creation incomplete,
        and the caller raises it as :class:`WorkingSetSeedFailedError`.
        """

        for jar in jars.values():
            if await holds_blob(self.cache, jar.sha256):
                continue
            if jar.member is not None:
                content = await asyncio.to_thread(spill.read, jar.member)
                await ingest_into_cache(self.cache, content)
                continue
            assert jar.entry is not None
            await _download_sha512_content(
                catalog=self.catalog,
                cache=self.cache,
                file=CatalogFile(
                    url=urls[jar.path],
                    filename=jar.filename,
                    size=jar.entry.size,
                    sha512=jar.entry.sha512,
                    primary=True,
                ),
                rewrite=False,
            )

    @staticmethod
    async def _ingested(jar: _Jar, content: bytes, *, loader: str) -> None:
        jar.size = len(content)
        jar.manifest = await run_archive_validation(
            parse_manifest_at_ingest, content, loader=loader
        )

    async def _files(
        self,
        writes: list[tuple[str, SpilledMember | str]],
        *,
        spill: ArchiveSpill,
        deadline: float,
    ) -> AsyncIterator[tuple[str, bytes | BinaryIO]]:
        """The files to publish, each a spilled member or a cached jar, read
        when its write comes."""

        for path, source in writes:
            if time.monotonic() > deadline:
                raise TimeoutError("the publish ran out of time")
            if isinstance(source, SpilledMember):
                yield path, spill.open(source)
                continue
            data = await _read_cached(self.cache, source)
            if data is None:
                raise PluginCacheBlobNotFoundError(source)
            yield path, data


@dataclass(frozen=True)
class SearchModpacks:
    """Search the catalog for modpacks to create a server from.

    Only a modpack with a version for the loader of a server type a pack can
    make is offered.
    """

    catalog: CatalogProvider

    async def __call__(
        self, *, query: str, limit: int = 20, offset: int = 0
    ) -> CatalogSearchResponse:
        loaders = [
            modrinth_loader_for_server_type(server_type)
            for server_type in LOADER_SERVER_TYPES.values()
        ]
        return await self.catalog.search_modpacks(
            query=query, loaders=loaders, limit=limit, offset=offset
        )


@dataclass(frozen=True)
class GetModpackProject:
    """A modpack project and every version of it.

    A version none of whose loaders is Fabric or Forge, the loaders a pack can
    make a server of, is listed too, so the user sees it; a creation from it
    is refused as for an uploaded pack.
    """

    catalog: CatalogProvider

    async def __call__(
        self, *, project_id_or_slug: str
    ) -> tuple[CatalogProject, list[CatalogVersion]]:
        project = await self.catalog.get_project(project_id_or_slug)
        versions = await self.catalog.list_versions(project_id_or_slug)
        return project, versions


def _is_jar(content_dir: str, path: str) -> bool:
    """Whether ``path`` is a jar directly in the content directory, which the
    Plugin API alone manages."""

    parts = path.split("/")
    return (
        len(parts) == 2
        and parts[0] == content_dir
        and parts[1].lower().endswith(_JAR_SUFFIXES)
    )


def _refuse_at_a_jar(content_dir: str, path: str) -> None:
    """Refuse a file at the content directory's name, or below a jar's name in
    it, which the Files API guards as the Plugin API's."""

    parts = path.split("/")
    if path == content_dir or (
        len(parts) > 2
        and parts[0] == content_dir
        and parts[1].lower().endswith(_JAR_SUFFIXES)
    ):
        raise InvalidFilePathError(path)


def _jar(content_dir: str, path: str, source: MrpackFile | SpilledMember) -> _Jar:
    """A row's jar at ``path``, named by the rule a restore names a jar on disk.

    Each character the upload rule refuses is replaced, and a name the plugin
    rule still refuses is :class:`InvalidFilePathError` ``invalid_filename``.
    A ``.jar.disabled`` name is a disabled plugin.
    """

    raw_name = path.removeprefix(f"{content_dir}/")
    disabled = raw_name.lower().endswith(".jar.disabled")
    clean_name = strip_disabled_suffix(raw_name) if disabled else raw_name
    filename = sanitize_plugin_filename(clean_name)
    if (
        not is_valid_plugin_filename(filename)
        or len(clean_name.encode("utf-8")) > MAX_PLUGIN_FILENAME_BYTES
    ):
        raise InvalidFilePathError(path, reason="invalid_filename")
    if isinstance(source, SpilledMember):
        return _Jar(path=path, filename=filename, enabled=not disabled, member=source)
    return _Jar(
        path=path,
        filename=filename,
        enabled=not disabled,
        entry=source,
        sha512=source.sha512,
    )


def _side(
    project: CatalogProject | None, entry: MrpackFile | None
) -> PluginSide | None:
    """Where a file of the pack is needed, or ``None`` when nothing says.

    A file the catalog knows takes the side a catalog install gives its
    project, which the pack's ``env`` can only narrow to the client. Else the
    pack's ``env`` says, read the same way, if it gives one. Only an explicit
    ``unsupported`` narrows a side.
    """

    client = None if entry is None else entry.client
    server = None if entry is None else entry.server
    if project is not None:
        if server == "unsupported":
            return "client"
        return side_from_modrinth(project.client_side, project.server_side)
    if client is None and server is None:
        return None
    return side_from_modrinth(client or "unknown", server or "unknown")


def _sha512(spill: ArchiveSpill, member: SpilledMember) -> str:
    hasher = hashlib.sha512()
    reader = spill.open(member)
    while chunk := reader.read(_HASH_CHUNK_BYTES):
        hasher.update(chunk)
    return hasher.hexdigest()


def _with_defaults(
    spill: ArchiveSpill, writes: list[tuple[str, SpilledMember | str]]
) -> list[tuple[str, SpilledMember | str]]:
    """``writes``, a root ``server.properties`` with a new server's defaults.

    The publish writes it over the file :class:`CreateServer` seeds. It is read whole,
    at most 4 MiB, so this runs on the archive pool.
    """

    return [
        (path, spill.add(path, with_new_server_defaults(spill.read(source))))
        if path == _PROPERTIES and isinstance(source, SpilledMember)
        else (path, source)
        for path, source in writes
    ]


def _row(
    jar: _Jar,
    *,
    server: Server,
    match: CatalogFileMatch | None,
    projects: dict[str, CatalogProject],
    installed_by: uuid.UUID | None,
    now: dt.datetime,
) -> ServerPlugin:
    """The plugin row of ``jar`` on ``server``.

    A jar the catalog knows by its SHA-512 is a ``modrinth`` row with the
    project's title and the version's required and incompatible dependencies,
    labelled from the bulk project lookup. Any other is ``unknown``: it was not
    uploaded by hand, and its origin is not known.
    """

    project = None if match is None else projects.get(match.project_id)
    title = project.title if project is not None else jar.manifest.mod_identifier
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server.id,
        rel_path=jar.path,
        filename=jar.filename,
        display_name=fitted_display_name(title or "", filename=jar.filename),
        description=None if project is None else project.description,
        loader_type=LoaderType.MOD,
        source=PluginSource.UNKNOWN if match is None else PluginSource.MODRINTH,
        source_project_id=None if match is None else match.project_id,
        source_version_id=None if match is None else match.version.version_id,
        version_number=None if match is None else match.version.version_number,
        checksum_sha512=jar.sha512,
        sha256=jar.sha256,
        size_bytes=jar.size,
        enabled=jar.enabled,
        installed_by=installed_by,
        created_at=now,
        updated_at=now,
        mod_identifier=jar.manifest.mod_identifier or None,
        provides=jar.manifest.provides,
        aliases=jar.manifest.aliases,
        provided_versions=jar.manifest.provided_versions,
        dependencies=jar.manifest.dependencies,
        mc_versions=jar.manifest.mc_versions,
        side=jar.side,
        mod_sides=jar.manifest.mod_sides,
        manifest_parser=jar.manifest.parser,
        catalog_dependencies=[]
        if match is None
        else _stored_dependencies(match, projects),
    )


def _stored_dependencies(
    match: CatalogFileMatch, projects: dict[str, CatalogProject]
) -> list[dict[str, object]]:
    """The version's required and incompatible dependencies, in the shape
    :func:`~.catalog.capture_catalog_dependencies` stores."""

    stored: list[dict[str, object]] = []
    for dep in match.version.dependencies:
        if dep.dependency_type not in _STORED_DEPENDENCY_TYPES or not dep.project_id:
            continue
        project = projects.get(dep.project_id)
        stored.append(
            {
                "project_id": dep.project_id,
                dep.dependency_type: True,
                "slug": None if project is None else project.slug,
                "title": None if project is None else fitted_label(project.title),
            }
        )
    return stored
