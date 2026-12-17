"""Catalog integration use cases (issue #1151).

All use cases load the server to derive loader + game-version facets from its
metadata. InstallFromCatalog follows the same at-rest gate, lifecycle-lock, and
FileStore write pattern as :class:`InstallPlugin`.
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
from mc_server_dashboard_api.servers.application.plugin_cache import (
    ingest_into_cache,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.application.plugins import (
    allocate_bedrock_port_if_geyser,
    holds_jar,
    reconciled,
    refuse_what_is_in_the_way,
    undo_on_failure,
    withdraw_install,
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
from mc_server_dashboard_api.servers.domain.entities import Server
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
    ServerNotFoundError,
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

# Modrinth's per-catalog-version dependency classifications we capture: required
# (issue #1321, drives validation/resolution) and incompatible (issue #1318,
# blocks resolution). The other types (optional/embedded) are not stored.
_REQUIRED_DEP_TYPE = "required"
_INCOMPATIBLE_DEP_TYPE = "incompatible"


async def _load(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> Server:
    server = await uow.servers.get_by_id(server_id)
    if server is None or server.community_id != community_id:
        raise ServerNotFoundError(str(server_id.value))
    return server


_CATALOG_DEPS_CONCURRENCY = 5  # Max parallel dep-project lookups at ingest.


async def capture_catalog_dependencies(
    catalog: CatalogProvider, version: CatalogVersion
) -> list[dict[str, object]]:
    """Capture a version's REQUIRED and INCOMPATIBLE catalog deps (issues #1321, #1318).

    Returns the persisted shape, keyed by ``project_id``, for each ``required`` and
    each ``incompatible`` catalog dependency edge of ``version``. A required edge is
    stored as ``{"project_id", "required": True, "slug", "title"}`` (drives missing-
    dep validation and resolution); an incompatible edge as ``{"project_id",
    "incompatible": True, "slug", "title"}`` (blocks resolution when the target is
    present, issue #1318). Each dep project's ``slug`` / ``title`` is fetched so the
    WebUI can render a human label without an extra Modrinth round-trip later; a
    failed/unavailable lookup leaves them ``None`` (best-effort, never aborts the
    install). Optional/embedded edges are not stored.

    The title is the label the WebUI shows, and the user did not type it, so one
    the display-name rule refuses is made to fit it, as the installed project's
    is (issue #4002). A dependency has no file to fall back to, so a title with
    nothing left to show is stored as ``None``, and the label falls back to the
    slug, then the project id.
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

    The name must end ``.jar``, and is sanitized (issues #1400, #3957). A name
    the plugin upload's rule still refuses once sanitized, such as one over 246
    bytes (issue #3988), is refused with the ``invalid_filename`` reason the
    upload routes give.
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
    ``server``. Anything else (the catalog's most common case, and any
    ``unknown``) is ``both`` -- the safe default that is present everywhere
    (issue #1308).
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
) -> tuple[bytes, str]:
    """Return ``(jar bytes, sha256)`` for a catalog ``file``, using the cache.

    Verifies the downloaded bytes against whichever integrity hash the source
    catalog publishes: Modrinth's SHA-512 or GeyserMC's SHA-256 (issue #1905).
    Both paths reuse the content-addressed cache when the blob is present, and
    both hash the jar off the event loop, since that takes over half a second for
    one near the 512 MiB cap (issue #4245).
    """

    if file.sha256:
        return await _resolve_sha256_content(catalog=catalog, cache=cache, file=file)
    return await _resolve_sha512_content(
        uow=uow, catalog=catalog, cache=cache, file=file
    )


async def _read_cached(cache: PluginCacheStore, sha256: str) -> bytes | None:
    """Return the cached blob's bytes, or ``None`` when the cache does not have them.

    The cache is a cache: a miss is a control-flow branch, not a fault, and the
    caller falls through to the download path. Reading is the presence check, so
    a blob the GC deletes while the resolver runs cannot slip through a
    has()-then-open() window (issue #2346). The bytes are buffered inside the
    ``try`` so a blob that disappears mid-stream discards its partial read
    instead of returning a truncated jar.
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
    """Resolve a file whose published integrity hash is SHA-256 (GeyserMC, #1905).

    The published SHA-256 *is* the content-cache key, so the cache lookup needs no
    SHA-512 indirection: a cached blob is served (and re-verified against the
    published hash, guarding storage tampering per #1402); otherwise the jar is
    downloaded, its SHA-256 verified, and the blob stored once (dedup-on-ingest).
    """

    cached = await _read_cached(cache, file.sha256)
    if cached is not None:
        cached_hash = (await asyncio.to_thread(hashlib.sha256, cached)).hexdigest()
        if cached_hash != file.sha256:
            raise CatalogChecksumMismatchError(
                f"cached blob {file.sha256} failed SHA-256 re-verification"
            )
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
    rewrite: bool = False,
) -> tuple[bytes, str]:
    """Resolve a file whose published integrity hash is SHA-512 (Modrinth).

    Download cache (issue #1306): if a prior install recorded this version's
    published SHA-512 against a cached SHA-256 whose blob still exists, the bytes
    are served from the cache and the HTTP download is skipped. Otherwise the jar
    is downloaded, its SHA-512 verified against the catalog hash, its SHA-256
    computed, and the blob stored once (dedup-on-ingest). With ``rewrite`` the
    blob is written either way, which restarts its store time (issue #4987).
    """

    if not file.sha512:
        raise CatalogChecksumMismatchError("no sha512 hash provided by catalog")

    async with uow:
        cached_sha256 = await uow.plugins.find_sha256_by_sha512(file.sha512)
    if cached_sha256 is not None:
        cached = await _read_cached(cache, cached_sha256)
        if cached is not None:
            # Re-verify integrity: the blob may have been corrupted or tampered
            # with in object storage since it was originally cached (issue #1402).
            cached_hash = (await asyncio.to_thread(hashlib.sha512, cached)).hexdigest()
            if cached_hash != file.sha512:
                raise CatalogChecksumMismatchError(
                    f"cached blob {cached_sha256} failed SHA-512 re-verification"
                )
            if rewrite:
                await ingest_into_cache(cache, cached, rewrite=True)
            return cached, cached_sha256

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
            server = await _load(self.uow, community_id, server_id)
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
            server = await _load(self.uow, community_id, server_id)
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

    Follows the same at-rest gate, lifecycle-lock, entity-creation, and
    UoW-commit pattern as :class:`InstallPlugin`, including Geyser detection
    against ``bedrock_port_range`` (issue #1541, ``None`` = gate off).
    """

    uow: UnitOfWork
    catalog: CatalogProvider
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
        project_id: str,
        version_id: str,
        installed_by: uuid.UUID | None = None,
        refuse_installed_mod_id: bool = False,
    ) -> ServerPlugin:
        # Phase 1: Read server metadata (no lock needed).
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)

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

        # Select primary file (fallback to first).
        primary = next((f for f in version.files if f.primary), None)
        if primary is None and version.files:
            primary = version.files[0]
        if primary is None:
            raise CatalogProjectNotFoundError(f"no files in version {version_id}")
        file = primary

        safe_filename = _catalog_filename(file)

        project = await self.catalog.get_project(project_id)

        # Phase 3: Resolve bytes from the cache or download + verify (no lock).
        # The download cache skips the HTTP fetch when this version is cached.
        content, sha256 = await _resolve_catalog_content(
            uow=self.uow,
            catalog=self.catalog,
            cache=self.cache,
            file=file,
        )

        # Parse the jar manifest for dependency metadata (issue #1307): the
        # uniform source, same as a local upload. Tolerant of an unreadable jar.
        # Opening the jar parses its whole zip directory, so the parse runs on
        # the archive-validation pool, as the upload's does (issue #3936).
        manifest = await run_archive_validation(
            parse_manifest_at_ingest, content, loader=loader
        )

        # Side (issue #1308): Modrinth's per-environment support is the most
        # accurate source, so it wins over the jar manifest hint here.
        # Paper plugins are always server-side only (issue #1342).
        if server.server_type is ServerType.PAPER:
            side: PluginSide = "server"
        else:
            side = side_from_modrinth(project.client_side, project.server_side)

        # Capture the version's required catalog deps (issue #1321), keyed by
        # project_id with a display label -- the source manifest deps often miss.
        catalog_dependencies = await capture_catalog_dependencies(self.catalog, version)

        # Phase 4: At-rest gate + write (hold lock, short duration).
        rel_path = f"{content_dir}/{safe_filename}"
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)

                self.file_store.validate_rel_path(rel_path)

                existing = await self.uow.plugins.get_by_rel_path(server_id, rel_path)
                if existing is not None:
                    raise PluginAlreadyExistsError(rel_path)

                # Guard: reject a second version of the same Modrinth project
                # on this server (issue #1332). Two versions of one mod crash
                # or produce undefined behavior at MC runtime. The request may
                # name the project by slug, so the row stores the canonical id
                # the catalog answered with (issue #4738). A row installed by
                # slug before that fix holds the slug, so the guard also
                # matches the identifier the request sent.
                for key in dict.fromkeys((project.project_id, project_id)):
                    by_project = await self.uow.plugins.get_by_source_project_id(
                        server_id, key
                    )
                    if by_project is not None:
                        raise PluginAlreadyExistsError(project.project_id)

                # Guard, for Resolve's apply only: a jar whose mod id an
                # installed plugin already declares as its own is a second copy
                # of that mod (issue #4742). A jar uploaded by hand records no
                # project id, so the guard above does not see it.
                if refuse_installed_mod_id and manifest.mod_identifier:
                    installed = await self.uow.plugins.list_for_server(server_id)
                    if any(
                        p.mod_identifier == manifest.mod_identifier for p in installed
                    ):
                        raise PluginAlreadyExistsError(manifest.mod_identifier)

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

                now = self.clock.now()
                plugin = ServerPlugin(
                    id=PluginId.new(),
                    server_id=server_id,
                    rel_path=rel_path,
                    filename=safe_filename,
                    # The user did not type the title, so a title the
                    # display-name rule refuses is made to fit it (issue #3988).
                    display_name=fitted_display_name(
                        project.title, filename=safe_filename
                    ),
                    description=project.description,
                    loader_type=loader_type,
                    # Provenance follows the catalog that served the project:
                    # Modrinth or GeyserMC (Floodgate-Spigot, issue #1905).
                    source=PluginSource(project.source),
                    source_project_id=project.project_id,
                    source_version_id=version_id,
                    version_number=version.version_number,
                    checksum_sha512=file.sha512 or None,
                    sha256=sha256,
                    size_bytes=len(content),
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
                    catalog_dependencies=catalog_dependencies,
                )
                bedrock_port = server.bedrock_port
                await self.uow.plugins.add(plugin)
                # Geyser detection (issue #1541): a Geyser install switches the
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
                # jar with no DB row (issue #1826), and a failed write takes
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
                        # name ``_catalog_filename`` bounds to 246 bytes, so the
                        # member-name rule admits it and its ``.disabled`` name,
                        # and this write does not ask it (issue #4008).
                        await self.file_store.write_file(
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=rel_path,
                            content=content,
                        )
                return plugin


# -- Update check & dependency value objects --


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


# -- Update check use cases --

_CATALOG_CONCURRENCY = 5  # Max parallel Modrinth API calls


async def _latest_update(
    catalog: CatalogProvider,
    plugin: ServerPlugin,
    loader: str,
    mc_version: str,
) -> PluginUpdateInfo:
    """Look *plugin*'s catalog project up for a newer version.

    A project the catalog does not find has no update (issues #4859, #5058).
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

    Covers both Modrinth- and GeyserMC-sourced plugins (issue #1916). The
    Modrinth plugins are looked up together by their files' SHA-512 (issue
    #4773), so the check costs a few catalog requests rather than one per
    plugin. A failure of that lookup propagates. A plugin the lookup does not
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
            server = await _load(self.uow, community_id, server_id)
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
            server = await _load(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        # Only a catalog-sourced plugin (Modrinth or GeyserMC) has an upstream to
        # re-resolve; a LOCAL upload never does (issue #1916).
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

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        plugin_id: PluginId,
        version_id: str,
    ) -> ServerPlugin:
        # Phase 1: Read server + plugin metadata (no lock).
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        # Only a catalog-sourced plugin (Modrinth or GeyserMC) can be updated in
        # place; a LOCAL upload has no upstream version to fetch (issue #1916).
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
        # The download cache skips the HTTP fetch when this version is cached.
        content, sha256 = await _resolve_catalog_content(
            uow=self.uow,
            catalog=self.catalog,
            cache=self.cache,
            file=file,
        )

        # Re-parse the new jar's manifest so the dependency metadata tracks the
        # updated version (issue #1307). Tolerant of an unreadable jar. On the
        # archive-validation pool, as in InstallFromCatalog (issue #3936).
        manifest = await run_archive_validation(
            parse_manifest_at_ingest, content, loader=loader
        )

        # Re-capture the new version's required catalog deps (issue #1321) so they
        # track the update, same as the manifest metadata above.
        catalog_dependencies = await capture_catalog_dependencies(self.catalog, version)

        # Phase 4: At-rest gate + write (hold lock, short duration). The new jar's
        # working-set path follows the (enabled, side) desired state (issue #1308):
        # a disabled server/both jar lives at the .disabled path, a client jar has
        # no file. Reconciling old -> new keeps rel_path and the on-disk file
        # consistent and never orphans the prior .disabled file.
        new_clean_path = f"{content_dir}/{safe_filename}"
        old_clean_path = strip_disabled_suffix(plugin.rel_path)
        old_path = current_working_set_path(plugin)
        new_path = working_set_path(
            clean_path=new_clean_path, enabled=plugin.enabled, side=plugin.side
        )
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await _load(self.uow, community_id, server_id)
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerFilesUnsettledError)

                self.file_store.validate_rel_path(new_clean_path)

                if new_path is not None and new_path != old_path:
                    existing = await self.uow.plugins.get_by_rel_path(
                        server_id, new_path
                    )
                    if existing is not None and existing.id != plugin_id:
                        raise PluginAlreadyExistsError(new_path)
                # A new name may hold a file that is not the new jar, which the
                # write would replace (issue #4684). Under the old name the
                # write replaces the plugin's own jar, and only a folder or a
                # symlink there is in the way (issue #4679).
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
                    # GeyserMC files publish no SHA-512 (empty string); store None
                    # so the row matches the install path (issue #1916).
                    checksum_sha512=file.sha512 or None,
                    sha256=sha256,
                    size_bytes=len(content),
                    enabled=plugin.enabled,
                    installed_by=plugin.installed_by,
                    created_at=plugin.created_at,
                    updated_at=now,
                    mod_identifier=manifest.mod_identifier or None,
                    provides=manifest.provides,
                    provided_versions=manifest.provided_versions,
                    dependencies=manifest.dependencies,
                    mc_versions=manifest.mc_versions,
                    side=plugin.side,
                    catalog_dependencies=catalog_dependencies,
                )
                await self.uow.plugins.update(updated_plugin)
                # As in InstallFromCatalog (issue #3927).
                await lock.ensure_held()
                await self.uow.commit()
                # Write the fresh bytes at the desired path and remove the old
                # file after the DB commit so a commit failure does not leave
                # diverged files (#1826), and put the row back on its old
                # version when the write fails (#4001): the old file is still
                # in place then. A write that landed keeps the new version, and
                # its old file goes as on success (#4231). A client-only jar has
                # no working-set file.
                if new_path is not None:
                    async with undo_on_failure(
                        self.uow,
                        lambda: self.uow.plugins.update(plugin),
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
                        # this write does not ask it (issue #4008).
                        await self.file_store.write_file(
                            community_id=community_id,
                            server_id=server_id,
                            rel_path=new_path,
                            content=content,
                        )
                # A failed delete of the old file puts the row back on its old
                # version too (#4472), in a block of its own, as it reads back
                # its own step: the old file gone. The new file stays beside the
                # old one, and a repeat writes it again and deletes the old one.
                if old_path is not None and old_path != new_path:
                    async with undo_on_failure(
                        self.uow,
                        lambda: self.uow.plugins.update(plugin),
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
            await _load(self.uow, community_id, server_id)
            plugin = await self.uow.plugins.get_by_id(server_id, plugin_id)
            all_plugins = await self.uow.plugins.list_for_server(server_id)
        if plugin is None:
            raise PluginNotFoundError(str(plugin_id.value))
        # Dependency listing stays Modrinth-only: GeyserMC's Floodgate declares no
        # catalog dependencies, so there is nothing to resolve for a GEYSER plugin.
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
        # hand-uploaded one too (issues #4742, #4915).
        provided = provided_set(all_plugins)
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
