"""Catalog integration use cases.

A search, a version list and an install take their loader and game-version facets
from the server's own metadata.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass

from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.catalog_deps import (
    provided_set,
    provides_dependency,
)
from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.plugin_cache import (
    ingest_into_cache,
)
from mc_server_dashboard_api.servers.application.plugin_java import (
    refuse_newer_java,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    run_plugin_check,
)
from mc_server_dashboard_api.servers.application.plugins import (
    allocate_bedrock_port_if_geyser,
    holds_jar,
    owing_files,
    reconciled,
    refuse_what_is_in_the_way,
    undo_on_failure,
    withdraw_install,
)
from mc_server_dashboard_api.servers.application.unfinished import (
    FinishOwedSteps,
    finish_first,
    refuse_owed_steps,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogDependency,
    CatalogFile,
    CatalogProject,
    CatalogProvider,
    CatalogSearchResponse,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.display_name import (
    fitted_display_name,
    fitted_label,
)
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    InvalidFilePathError,
    PluginAlreadyExistsError,
    PluginCacheBlobNotFoundError,
    PluginNotFoundError,
    ServerFileNotFoundError,
    ServerFilesUnsettledError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    CATALOG_SOURCES,
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
    before_change,
    content_dir_for_server_type,
    current_working_set_path,
    is_valid_plugin_filename,
    loader_type_for_server_type,
    modrinth_loader_for_server_type,
    sanitize_plugin_filename,
    strip_disabled_suffix,
    working_set_path,
    working_set_present,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    ServerType,
)

# Modrinth's per-catalog-version dependency classifications we store: required
# (drives validation and resolution) and incompatible (blocks resolution).
_REQUIRED_DEP_TYPE = "required"
_INCOMPATIBLE_DEP_TYPE = "incompatible"


_CATALOG_DEPS_CONCURRENCY = 5  # Max parallel dep-project lookups at ingest.


async def capture_catalog_dependencies(
    catalog: CatalogProvider, version: CatalogVersion
) -> list[dict[str, object]]:
    """Capture a version's REQUIRED and INCOMPATIBLE catalog deps.

    Returns the persisted shape (``catalog_deps.py``). Each dep project's ``slug`` /
    ``title`` is fetched so the WebUI can render a human label without an extra
    Modrinth round-trip later; a failed lookup leaves them ``None`` and never
    aborts the install. Optional/embedded edges are not stored.

    The title is the label the WebUI shows, and the user did not type it, so one
    the display-name rule refuses is made to fit it, as the installed project's
    is. A dependency has no file to fall back to, so a title with nothing left to
    show is stored as ``None``.
    """

    captured = [
        dep
        for dep in version.dependencies
        if dep.dependency_type in (_REQUIRED_DEP_TYPE, _INCOMPATIBLE_DEP_TYPE)
        and dep.project_id
    ]
    sem = asyncio.Semaphore(_CATALOG_DEPS_CONCURRENCY)

    async def _label(dep: CatalogDependency) -> dict[str, object]:
        slug: str | None = None
        title: str | None = None
        async with sem:
            try:
                proj = await catalog.get_project(dep.project_id)
                slug = proj.slug
                title = fitted_label(proj.title)
            except (CatalogUpstreamFailedError, CatalogProjectNotFoundError):
                pass
        kind = (
            "required" if dep.dependency_type == _REQUIRED_DEP_TYPE else "incompatible"
        )
        return {
            "project_id": dep.project_id,
            kind: True,
            "slug": slug,
            "title": title,
        }

    return list(await asyncio.gather(*(_label(dep) for dep in captured)))


def _catalog_filename(file: CatalogFile) -> str:
    """The name a catalog file is installed under, or :class:`InvalidFilePathError`.

    The name must end ``.jar``, and is sanitized. A name the plugin upload's rule
    still refuses once sanitized, such as one over 246 bytes, is refused with the
    ``invalid_filename`` reason the upload routes give.
    """

    if not file.filename.lower().endswith(".jar"):
        raise InvalidFilePathError(f"catalog file is not a jar: {file.filename!r}")
    safe = sanitize_plugin_filename(file.filename)
    if not is_valid_plugin_filename(safe):
        raise InvalidFilePathError(
            f"catalog file name cannot name a file: {safe!r}",
            reason="invalid_filename",
        )
    return safe


def side_from_modrinth(client_side: str, server_side: str) -> PluginSide:
    """Map Modrinth ``client_side`` / ``server_side`` to a :data:`PluginSide`.

    Modrinth declares each environment as ``required`` / ``optional`` /
    ``unsupported`` / ``unknown``. Only an explicit ``unsupported`` on one side
    narrows the result: server-unsupported -> ``client``, client-unsupported ->
    ``server``. Anything else is ``both``, the safe default that is present
    everywhere.
    """

    if server_side == "unsupported" and client_side != "unsupported":
        return "client"
    if client_side == "unsupported" and server_side != "unsupported":
        return "server"
    return "both"


async def _resolve_catalog_content(
    *,
    uow: UnitOfWork,
    catalog: CatalogProvider,
    cache: PluginCacheStore,
    file: CatalogFile,
) -> tuple[bytes, str, str]:
    """Return ``(jar bytes, sha256, sha512)`` for a catalog ``file``, using the cache.

    Verifies the downloaded bytes against whichever integrity hash the source
    catalog publishes: Modrinth's SHA-512 or GeyserMC's SHA-256. Both paths reuse
    the content-addressed cache when the blob is present, and both hash the jar
    off the event loop, since that takes over half a second for one near the
    512 MiB cap. The SHA-512 is the jar's for both: GeyserMC publishes none, so it
    is computed from the bytes.

    Both write the jar to the cache even when the cache already holds its blob,
    which restarts the blob's store time, so that the plugin-cache GC does not take
    it for an old orphan before the row naming it commits.
    """

    if file.sha256:
        content, sha256 = await _resolve_sha256_content(
            catalog=catalog, cache=cache, file=file
        )
        sha512 = (await asyncio.to_thread(hashlib.sha512, content)).hexdigest()
        return content, sha256, sha512
    content, sha256 = await _resolve_sha512_content(
        uow=uow, catalog=catalog, cache=cache, file=file
    )
    return content, sha256, file.sha512


async def _read_cached(cache: PluginCacheStore, sha256: str) -> bytes | None:
    """Return the cached blob's bytes, or ``None`` when the cache does not have them.

    Reading is the presence check, so a blob the GC deletes while the resolver
    runs cannot slip through a window between a check and an open. The bytes are
    buffered inside the ``try`` so a blob that disappears mid-stream discards its
    partial read instead of returning a truncated jar.
    """

    try:
        return b"".join([chunk async for chunk in cache.open(sha256)])
    except PluginCacheBlobNotFoundError:
        return None


async def _resolve_sha256_content(
    *,
    catalog: CatalogProvider,
    cache: PluginCacheStore,
    file: CatalogFile,
) -> tuple[bytes, str]:
    """Resolve a file whose published integrity hash is SHA-256 (GeyserMC).

    The published SHA-256 *is* the content-cache key, so the cache lookup needs no
    SHA-512 indirection. A cached blob is re-verified against the published hash,
    which guards against tampering in storage, and then written again.
    """

    cached = await _read_cached(cache, file.sha256)
    if cached is not None:
        cached_hash = (await asyncio.to_thread(hashlib.sha256, cached)).hexdigest()
        if cached_hash != file.sha256:
            raise CatalogChecksumMismatchError(
                f"cached blob {file.sha256} failed SHA-256 re-verification"
            )
        await ingest_into_cache(cache, cached, rewrite=True)
        return cached, file.sha256

    content = await catalog.download_file(file.url)
    computed_hash = (await asyncio.to_thread(hashlib.sha256, content)).hexdigest()
    if computed_hash != file.sha256:
        raise CatalogChecksumMismatchError(
            f"expected {file.sha256}, got {computed_hash}"
        )
    sha256 = await ingest_into_cache(cache, content)
    return content, sha256


async def _resolve_sha512_content(
    *,
    uow: UnitOfWork,
    catalog: CatalogProvider,
    cache: PluginCacheStore,
    file: CatalogFile,
) -> tuple[bytes, str]:
    """Resolve a file whose published integrity hash is SHA-512 (Modrinth).

    If a prior install recorded this version's published SHA-512 against a cached
    SHA-256 whose blob still exists and has that SHA-512, the bytes are served from
    the cache and the HTTP download is skipped. A blob with another SHA-512 is a
    cache miss: the row may be any community's, and the blob may have been corrupted
    in object storage since it was cached. Either way the jar is written to the
    cache, over any blob cached under its key, which restarts its store time.

    The published SHA-512 must be the catalog's own word. One a user sends is no
    proof that they may read the jar, which another community may have uploaded:
    :func:`_download_sha512_content` takes such a file.
    """

    if not file.sha512:
        raise CatalogChecksumMismatchError("no sha512 hash provided by catalog")

    async with uow:
        cached_sha256 = await uow.plugins.find_sha256_by_sha512(file.sha512)
    if cached_sha256 is not None:
        cached = await _read_cached(cache, cached_sha256)
        if cached is not None:
            cached_hash = (await asyncio.to_thread(hashlib.sha512, cached)).hexdigest()
            if cached_hash == file.sha512:
                await ingest_into_cache(cache, cached, rewrite=True)
                return cached, cached_sha256

    return await _download_sha512_content(
        catalog=catalog, cache=cache, file=file, rewrite=True
    )


async def _download_sha512_content(
    *,
    catalog: CatalogProvider,
    cache: PluginCacheStore,
    file: CatalogFile,
    rewrite: bool,
) -> tuple[bytes, str]:
    """Download ``file``, check its SHA-512 and store it in the cache."""

    content = await catalog.download_file(file.url)
    computed_hash = (await asyncio.to_thread(hashlib.sha512, content)).hexdigest()
    if computed_hash != file.sha512:
        raise CatalogChecksumMismatchError(
            f"expected {file.sha512}, got {computed_hash}"
        )
    sha256 = await ingest_into_cache(cache, content, rewrite=rewrite)
    return content, sha256


@dataclass(frozen=True)
class SearchCatalog:
    """Search the external catalog with auto-applied loader + game-version facets."""

    uow: UnitOfWork
    catalog: CatalogProvider

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        query: str,
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogSearchResponse:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            loader = modrinth_loader_for_server_type(server.server_type)
        return await self.catalog.search(
            query=query,
            loader=loader,
            game_versions=[server.mc_version],
            limit=limit,
            offset=offset,
        )


@dataclass(frozen=True)
class GetCatalogProject:
    """Fetch project detail + compatible versions from the catalog."""

    uow: UnitOfWork
    catalog: CatalogProvider

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        project_id_or_slug: str,
    ) -> tuple[CatalogProject, list[CatalogVersion]]:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            loader = modrinth_loader_for_server_type(server.server_type)
        project = await self.catalog.get_project(project_id_or_slug)
        versions = await self.catalog.list_versions(
            project_id_or_slug,
            loader=loader,
            game_versions=[server.mc_version],
        )
        return project, versions


@dataclass(frozen=True)
class InstallFromCatalog:
    """Download a catalog version and install it into the server's content dir.

    Follows the same at-rest gate, lifecycle lock and commit order as
    :class:`InstallPlugin`, including Geyser detection against
    ``bedrock_port_range`` (``None`` = gate off).
    """

    uow: UnitOfWork
    catalog: CatalogProvider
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
        project_id: str,
        version_id: str,
        installed_by: uuid.UUID | None = None,
        refuse_installed_mod_id: bool = False,
        on_server: bool = False,
        on_player: bool = False,
    ) -> ServerPlugin:
        await finish_first(
            self.uow, self.finish, community_id=community_id, server_id=server_id
        )

        # Phase 1: Read server metadata (no lock needed).
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)

        content_dir = content_dir_for_server_type(server.server_type)
        loader_type = loader_type_for_server_type(server.server_type)
        loader = modrinth_loader_for_server_type(server.server_type)

        # Phase 2: Fetch from catalog (no lock, no DB).
        versions = await self.catalog.list_versions(
            project_id,
            loader=loader,
            game_versions=[server.mc_version],
        )
        version = next((v for v in versions if v.version_id == version_id), None)
        if version is None:
            raise CatalogProjectNotFoundError(
                f"version {version_id} not found for project {project_id}"
            )

        primary = next((f for f in version.files if f.primary), None)
        if primary is None and version.files:
            primary = version.files[0]
        if primary is None:
            raise CatalogProjectNotFoundError(f"no files in version {version_id}")
        file = primary

        safe_filename = _catalog_filename(file)

        project = await self.catalog.get_project(project_id)

        # Phase 3: Resolve bytes from the cache or download + verify (no lock).
        content, sha256, sha512 = await _resolve_catalog_content(
            uow=self.uow,
            catalog=self.catalog,
            cache=self.cache,
            file=file,
        )

        # Tolerant of an unreadable jar. Opening the jar parses its whole zip
        # directory, so the parse runs on the archive-validation pool.
        manifest = await run_archive_validation(
            parse_manifest_at_ingest, content, loader=loader
        )
        await run_archive_validation(
            refuse_newer_java,
            content,
            server_type=server.server_type,
            mc_version=server.mc_version,
        )

        # Modrinth's per-environment support is more accurate than the jar
        # manifest's hint, so it wins here. Paper plugins are always server-side.
        if server.server_type is ServerType.PAPER:
            side: PluginSide = "server"
        else:
            side = side_from_modrinth(project.client_side, project.server_side)
        # For Resolve's apply only: a dependency of a plugin on the server has to be
        # on the server too. So has a jar whose manifest says it is for clients only:
        # Fabric Loader does not load it there, but does not start without it either.
        # The loader makes no difference between a server and a player's machine, so
        # the same goes for a dependency of a plugin that players load.
        if (on_server and side == "client") or (
            on_player and side == "server" and server.server_type != ServerType.PAPER
        ):
            side = "both"

        catalog_dependencies = await capture_catalog_dependencies(self.catalog, version)

        # Phase 4: At-rest gate + write (hold lock, short duration).
        rel_path = f"{content_dir}/{safe_filename}"
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)
                await refuse_owed_steps(self.uow, server)

                self.file_store.validate_rel_path(rel_path)

                existing = await self.uow.plugins.get_by_rel_path(server_id, rel_path)
                if existing is not None:
                    raise PluginAlreadyExistsError(rel_path)

                # Two versions of one mod crash or misbehave at runtime, so a
                # second version of the same project is refused. The request may
                # name the project by slug, so the row stores the canonical id the
                # catalog answered with. A row may still hold the slug it was
                # installed by, so the guard also matches the identifier the
                # request sent.
                for key in dict.fromkeys((project.project_id, project_id)):
                    by_project = await self.uow.plugins.get_by_source_project_id(
                        server_id, key
                    )
                    if by_project is not None:
                        raise PluginAlreadyExistsError(project.project_id)

                # Guard, for Resolve's apply only: a jar whose mod id an
                # installed plugin already declares as its own is a second copy
                # of that mod. A jar uploaded by hand records no project id, so
                # the guard above does not see it.
                if refuse_installed_mod_id and manifest.mod_identifier:
                    installed = await self.uow.plugins.list_for_server(server_id)
                    if any(
                        p.mod_identifier == manifest.mod_identifier for p in installed
                    ):
                        raise PluginAlreadyExistsError(manifest.mod_identifier)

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

                now = self.clock.now()
                plugin = ServerPlugin(
                    id=PluginId.new(),
                    server_id=server_id,
                    rel_path=rel_path,
                    filename=safe_filename,
                    # The user did not type the title, so a title the
                    # display-name rule refuses is made to fit it.
                    display_name=fitted_display_name(
                        project.title, filename=safe_filename
                    ),
                    description=project.description,
                    loader_type=loader_type,
                    source=PluginSource(project.source),
                    source_project_id=project.project_id,
                    source_version_id=version_id,
                    version_number=version.version_number,
                    checksum_sha512=sha512,
                    sha256=sha256,
                    size_bytes=len(content),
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
                    catalog_dependencies=catalog_dependencies,
                )
                if working_set_present(enabled=True, side=side):
                    plugin.previous = before_change(plugin, None)
                bedrock_port = server.bedrock_port
                await self.uow.plugins.add(plugin)
                # A Geyser install allocates the server's public UDP port in the
                # same transaction as the plugin row.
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
                        # name ``_catalog_filename`` bounds to 246 bytes, so the
                        # member-name rule admits it and its ``.disabled`` name,
                        # and this write does not ask it.
                        await self.file_store.write_file(
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=rel_path,
                            content=content,
                            keep_version=False,
                        )
                return plugin


@dataclass(frozen=True)
class PluginUpdateInfo:
    """Update availability for one installed plugin."""

    plugin: ServerPlugin
    latest_version: CatalogVersion | None  # None = no newer version


@dataclass(frozen=True)
class PluginDependencyInfo:
    """One dependency of an installed plugin version."""

    project_id: str
    version_id: str | None
    dependency_type: str
    project_title: str | None
    project_slug: str | None
    installed: bool


_CATALOG_CONCURRENCY = 5  # Max parallel Modrinth API calls


async def _latest_update(
    catalog: CatalogProvider,
    plugin: ServerPlugin,
    loader: str,
    mc_version: str,
) -> PluginUpdateInfo:
    """Look *plugin*'s catalog project up for a newer version.

    A project the catalog does not find has no update.
    An upstream failure propagates.
    """
    try:
        versions = await catalog.list_versions(
            plugin.source_project_id or "",
            loader=loader,
            game_versions=[mc_version],
        )
    except CatalogProjectNotFoundError:
        return PluginUpdateInfo(plugin=plugin, latest_version=None)
    latest = versions[0] if versions else None
    if latest and latest.version_id != plugin.source_version_id:
        return PluginUpdateInfo(plugin=plugin, latest_version=latest)
    return PluginUpdateInfo(plugin=plugin, latest_version=None)


async def _check_one(
    catalog: CatalogProvider,
    plugin: ServerPlugin,
    loader: str,
    mc_version: str,
    sem: asyncio.Semaphore,
) -> PluginUpdateInfo:
    """Check a single plugin for updates, bounded by *sem*.

    An upstream failure shows the plugin with no update.
    """
    async with sem:
        try:
            return await _latest_update(catalog, plugin, loader, mc_version)
        except CatalogUpstreamFailedError:
            return PluginUpdateInfo(plugin=plugin, latest_version=None)


@dataclass(frozen=True)
class CheckUpdates:
    """Batch check for newer catalog versions of all catalog-sourced plugins.

    Covers both Modrinth- and GeyserMC-sourced plugins. The Modrinth plugins are
    looked up together by their files' SHA-512, so the check costs a few catalog
    requests rather than one per plugin. A failure of that lookup propagates. A
    plugin the lookup does not
    answer (a GeyserMC plugin, a row with no SHA-512, a file the catalog no
    longer lists, a file Modrinth knows but with no version for this server's
    loader and game version) is checked on its own through the routing catalog.
    """

    uow: UnitOfWork
    catalog: CatalogProvider

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
    ) -> list[PluginUpdateInfo]:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            loader = modrinth_loader_for_server_type(server.server_type)
            plugins = await self.uow.plugins.list_catalog_plugins(server_id)

        sha512s = sorted(
            {
                p.checksum_sha512
                for p in plugins
                if p.source is PluginSource.MODRINTH and p.checksum_sha512
            }
        )
        answered = (
            await self.catalog.latest_versions_by_sha512(
                sha512s, loader=loader, game_versions=[server.mc_version]
            )
            if sha512s
            else {}
        )
        sem = asyncio.Semaphore(_CATALOG_CONCURRENCY)

        async def _check(plugin: ServerPlugin) -> PluginUpdateInfo:
            latest = (
                answered.get(plugin.checksum_sha512)
                if plugin.source is PluginSource.MODRINTH and plugin.checksum_sha512
                else None
            )
            if latest is None:
                return await _check_one(
                    self.catalog, plugin, loader, server.mc_version, sem
                )
            if latest.version_id != plugin.source_version_id:
                return PluginUpdateInfo(plugin=plugin, latest_version=latest)
            return PluginUpdateInfo(plugin=plugin, latest_version=None)

        results = await asyncio.gather(*(_check(plugin) for plugin in plugins))
        return list(results)


@dataclass(frozen=True)
class CheckPluginUpdate:
    """Single-plugin update check."""

    uow: UnitOfWork
    catalog: CatalogProvider

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
    ) -> PluginUpdateInfo:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        # Only a catalog-sourced plugin (Modrinth or GeyserMC) has an upstream to
        # re-resolve.
        if plugin.source not in CATALOG_SOURCES:
            return PluginUpdateInfo(plugin=plugin, latest_version=None)

        loader = modrinth_loader_for_server_type(server.server_type)
        return await _latest_update(self.catalog, plugin, loader, server.mc_version)


@dataclass(frozen=True)
class UpdatePlugin:
    """Download a newer catalog version and replace the installed jar.

    Follows the same phased pattern as :class:`InstallFromCatalog`.
    """

    uow: UnitOfWork
    catalog: CatalogProvider
    file_store: FileStore
    cache: PluginCacheStore
    clock: Clock
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    finish: FinishOwedSteps | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
        version_id: str,
    ) -> ServerPlugin:
        await finish_first(
            self.uow, self.finish, community_id=community_id, server_id=server_id
        )

        # Phase 1: Read server + plugin metadata (no lock).
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        # Only a catalog-sourced plugin (Modrinth or GeyserMC) has an upstream
        # version to fetch.
        if plugin.source not in CATALOG_SOURCES:
            raise PluginNotFoundError(str(plugin_id.value))

        content_dir = content_dir_for_server_type(server.server_type)
        loader = modrinth_loader_for_server_type(server.server_type)

        # Phase 2: Fetch version from catalog, select primary file, validate .jar.
        versions = await self.catalog.list_versions(
            plugin.source_project_id or "",
            loader=loader,
            game_versions=[server.mc_version],
        )
        version = next((v for v in versions if v.version_id == version_id), None)
        if version is None:
            raise CatalogProjectNotFoundError(
                f"version {version_id} not found for project {plugin.source_project_id}"
            )

        primary = next((f for f in version.files if f.primary), None)
        if primary is None and version.files:
            primary = version.files[0]
        if primary is None:
            raise CatalogProjectNotFoundError(f"no files in version {version_id}")
        file = primary

        safe_filename = _catalog_filename(file)

        # Phase 3: Resolve bytes from the cache or download + verify (no lock).
        content, sha256, sha512 = await _resolve_catalog_content(
            uow=self.uow,
            catalog=self.catalog,
            cache=self.cache,
            file=file,
        )

        # Tolerant of an unreadable jar, and on the archive-validation pool, as in
        # InstallFromCatalog.
        manifest = await run_archive_validation(
            parse_manifest_at_ingest, content, loader=loader
        )
        await run_archive_validation(
            refuse_newer_java,
            content,
            server_type=server.server_type,
            mc_version=server.mc_version,
        )

        catalog_dependencies = await capture_catalog_dependencies(self.catalog, version)

        # Phase 4: At-rest gate + write (hold lock, short duration). The new jar's
        # working-set path follows the plugin's (enabled, side) state: a disabled
        # server/both jar lives at the .disabled path, a client jar has no file.
        new_clean_path = f"{content_dir}/{safe_filename}"
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)
                await refuse_owed_steps(self.uow, server)

                self.file_store.validate_rel_path(new_clean_path)

                # Read again: it may have been removed, toggled or moved to another
                # side during the download.
                plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
                if plugin is None:
                    raise PluginNotFoundError(str(plugin_id.value))
                old_row = plugin
                old_clean_path = strip_disabled_suffix(plugin.rel_path)
                old_path = current_working_set_path(plugin)
                new_path = working_set_path(
                    clean_path=new_clean_path, enabled=plugin.enabled, side=plugin.side
                )

                if new_path is not None and new_path != old_path:
                    existing = await self.uow.plugins.get_by_rel_path(
                        server_id, new_path
                    )
                    if existing is not None and existing.id != plugin_id:
                        raise PluginAlreadyExistsError(new_path)
                # A new name may hold a file that is not the new jar, which the
                # write would replace. Under the old name the write replaces the
                # plugin's own jar, and only a folder or a symlink there is in the
                # way.
                if new_path is not None:
                    await refuse_what_is_in_the_way(
                        self.file_store,
                        community_id=community_id,
                        server_id=server_id,
                        rel_path=new_path,
                        sha256=sha256,
                        own_name=new_path == old_path,
                    )

                now = self.clock.now()
                updated_plugin = ServerPlugin(
                    id=plugin.id,
                    server_id=plugin.server_id,
                    rel_path=new_path if new_path is not None else new_clean_path,
                    filename=safe_filename,
                    display_name=plugin.display_name,
                    description=plugin.description,
                    loader_type=plugin.loader_type,
                    source=plugin.source,
                    source_project_id=plugin.source_project_id,
                    source_version_id=version_id,
                    version_number=version.version_number,
                    checksum_sha512=sha512,
                    sha256=sha256,
                    size_bytes=len(content),
                    enabled=plugin.enabled,
                    installed_by=plugin.installed_by,
                    created_at=plugin.created_at,
                    updated_at=now,
                    mod_identifier=manifest.mod_identifier or None,
                    provides=manifest.provides,
                    aliases=manifest.aliases,
                    provided_versions=manifest.provided_versions,
                    dependencies=manifest.dependencies,
                    mc_versions=manifest.mc_versions,
                    side=plugin.side,
                    mod_sides=manifest.mod_sides,
                    manifest_parser=manifest.parser,
                    catalog_dependencies=catalog_dependencies,
                )
                if new_path is not None:
                    updated_plugin.previous = before_change(updated_plugin, old_row)
                await self.uow.plugins.update(updated_plugin)
                # As in InstallFromCatalog.
                await lock.ensure_held()
                await self.uow.commit()
                # Write the fresh bytes at the desired path and remove the old
                # file after the DB commit so a commit failure does not leave
                # diverged files, and put the row back on its old version when the
                # write fails: the old file is still in place then. A write that
                # landed keeps the new version, and its old file goes as on
                # success. A client-only jar has no working-set file.
                async with owing_files(self.uow, updated_plugin):
                    if new_path is not None:
                        async with undo_on_failure(
                            self.uow,
                            lambda: self.uow.plugins.update(old_row),
                            landed=lambda: holds_jar(
                                self.file_store,
                                community_id=community_id,
                                server_id=server_id,
                                rel_path=new_path,
                                sha256=sha256,
                            ),
                            server_id=server_id,
                        ):
                            # ``<content dir>/<filename>``, ``.disabled`` or not: one
                            # level deep, under a name ``_catalog_filename`` bounds
                            # to 246 bytes, so the member-name rule admits it, and
                            # this write does not ask it.
                            await self.file_store.write_file(
                                community_id=community_id,
                                server_id=server_id,
                                rel_path=new_path,
                                content=content,
                                keep_version=False,
                            )
                    # A failed delete of the old file puts the row back on its old
                    # version too, in a block of its own, as it reads back its own
                    # step: the old file gone. The new file stays beside the old one,
                    # and a repeat writes it again and deletes the old one.
                    if old_path is not None and old_path != new_path:
                        async with undo_on_failure(
                            self.uow,
                            lambda: self.uow.plugins.update(old_row),
                            landed=lambda: reconciled(
                                self.file_store,
                                community_id=community_id,
                                server_id=server_id,
                                clean_path=old_clean_path,
                                current_path=old_path,
                                desired_path=None,
                            ),
                            server_id=server_id,
                        ):
                            try:
                                await self.file_store.delete_file(
                                    community_id=community_id,
                                    server_id=server_id,
                                    rel_path=old_path,
                                    keep_version=False,
                                )
                            except ServerFileNotFoundError:
                                pass
                return updated_plugin


@dataclass(frozen=True)
class ListPluginDependencies:
    """List dependencies for an installed plugin version."""

    uow: UnitOfWork
    catalog: CatalogProvider

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
    ) -> list[PluginDependencyInfo]:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
            all_plugins = await self.uow.plugins.list_for_server(server_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        # GeyserMC's Floodgate declares no catalog dependencies, so there is
        # nothing to resolve for a GEYSER plugin.
        if plugin.source is not PluginSource.MODRINTH:
            return []

        versions = await self.catalog.list_versions(plugin.source_project_id or "")
        installed_version = next(
            (v for v in versions if v.version_id == plugin.source_version_id),
            None,
        )
        if installed_version is None:
            return []

        # The validator's match: a plugin that is the project, or that provides
        # a mod id equal to the project's id or to the slug fetched below, a
        # hand-uploaded one too. In a thread, so that a costly set does not hold the
        # event loop.
        provided = await run_plugin_check(provided_set, all_plugins)
        sem = asyncio.Semaphore(_CATALOG_CONCURRENCY)

        async def _fetch_dep(dep: CatalogDependency) -> PluginDependencyInfo:
            async with sem:
                project_title: str | None = None
                project_slug: str | None = None
                try:
                    proj = await self.catalog.get_project(dep.project_id)
                    project_title = proj.title
                    project_slug = proj.slug
                except (CatalogUpstreamFailedError, CatalogProjectNotFoundError):
                    pass
                return PluginDependencyInfo(
                    project_id=dep.project_id,
                    version_id=dep.version_id,
                    dependency_type=dep.dependency_type,
                    project_title=project_title,
                    project_slug=project_slug,
                    installed=provides_dependency(
                        provided,
                        dep.project_id,
                        () if project_slug is None else (project_slug,),
                        enabled=False,
                    ),
                )

        results = await asyncio.gather(
            *(_fetch_dep(dep) for dep in installed_version.dependencies)
        )
        return list(results)
