"""Client modpack use cases.

Players only need the *client* mods of a server's set. These read-only use cases
(``plugin:read``) expose them per server: :class:`ListClientMods` lists the
enabled plugins whose side is ``client`` or ``both``,
:class:`DownloadClientModpack` streams their cached jars as a single zip, and
:class:`DownloadClientMrpack` as a Modrinth modpack.

The two downloads refuse a server that owes the steps of a restore or a plugin change
(:func:`~.unfinished.unfinished`): until those run, its rows can still name the mods
from before the change. A start and an export run such steps first; the downloads do
not, and raise :class:`WorkingSetSeedFailedError`, as a start that could not run them
does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass

from mc_server_dashboard_api.servers.application.client_modpack_zip import (
    client_jars,
    stream_client_modpack,
    stream_zip,
)
from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.mrpack import (
    INDEX_FILENAME,
    LOADER_IDS,
    write_client_pack,
)
from mc_server_dashboard_api.servers.application.unfinished import (
    Unfinished,
    unfinished,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import CatalogProvider
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    UnsupportedPluginServerTypeError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.loader_versions import LoaderVersions
from mc_server_dashboard_api.servers.domain.plugin import (
    ServerPlugin,
    content_dir_for_server_type,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId


def _is_client_mod(plugin: ServerPlugin) -> bool:
    """Whether ``plugin`` belongs in the client modpack (enabled, client-relevant)."""

    return plugin.enabled and plugin.side in ("client", "both")


async def _client_mods(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> tuple[Server, list[ServerPlugin]]:
    server = await load_server(uow, community_id, server_id)
    # Refuses a server type that takes no plugins.
    content_dir_for_server_type(server.server_type)
    plugins = await uow.plugins.list_for_server(server_id)
    return server, [p for p in plugins if _is_client_mod(p)]


async def _downloadable_client_mods(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> tuple[Server, list[ServerPlugin]]:
    server, mods = await _client_mods(uow, community_id, server_id)
    if await unfinished(uow, server) is Unfinished.STEPS:
        raise WorkingSetSeedFailedError(str(server_id.value), committed=False)
    return server, mods


@dataclass(frozen=True)
class ListClientMods:
    """List a server's enabled client-relevant plugins (``plugin:read``)."""

    uow: UnitOfWork

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[ServerPlugin]:
        async with self.uow:
            _, mods = await _client_mods(self.uow, community_id, server_id)
        return mods


@dataclass(frozen=True)
class DownloadClientModpack:
    """Stream a server's client mods as a zip (``plugin:read``)."""

    uow: UnitOfWork
    cache: PluginCacheStore

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> AsyncIterator[bytes]:
        async with self.uow:
            _, mods = await _downloadable_client_mods(self.uow, community_id, server_id)
        return stream_client_modpack(self.cache, mods)


@dataclass(frozen=True)
class ClientMrpack:
    """A ``.mrpack`` not yet begun: the server's name, to save it under, and the
    stream of the pack."""

    server_name: str
    stream: AsyncIterator[bytes]


@dataclass(frozen=True)
class DownloadClientMrpack:
    """Stream a server's client mods as a Modrinth modpack (``plugin:read``).

    The pack holds the client mods ``mods.zip`` holds, under the same names. A
    server whose type has no loader in :data:`.mrpack.LOADER_IDS`, Paper or
    NeoForge, is :class:`UnsupportedPluginServerTypeError`, as vanilla is.

    The stream is not begun here. Its first step resolves the loader version
    and looks each client jar's SHA-512 up on the catalog, in bulk; neither is
    stored, so each download runs both. A jar the catalog hosts is listed in
    the index (:func:`.mrpack.write_client_pack`), and the others are read from
    the cache into the pack, the index last. So the loader, the lookup and an
    embedded jar the cache lacks all fail before the stream's first chunk:
    :class:`~.version_validator.CatalogUnavailableError`,
    :class:`CatalogUpstreamFailedError` and the cache's errors.
    """

    uow: UnitOfWork
    cache: PluginCacheStore
    catalog: CatalogProvider
    loader_versions: LoaderVersions
    clock: Clock

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> ClientMrpack:
        async with self.uow:
            server, mods = await _downloadable_client_mods(
                self.uow, community_id, server_id
            )
        if server.server_type not in LOADER_IDS:
            raise UnsupportedPluginServerTypeError(server.server_type.value)
        return ClientMrpack(
            server_name=server.name.value, stream=self._stream(server, mods)
        )

    async def _stream(
        self, server: Server, mods: list[ServerPlugin]
    ) -> AsyncIterator[bytes]:
        loader_version = await self.loader_versions.current(
            server_type=server.server_type.value, mc_version=server.mc_version
        )
        jars = client_jars(mods)
        sha512s = sorted(
            {sha512 for jar in jars if (sha512 := jar.plugin.checksum_sha512)}
        )
        matches = await self.catalog.versions_by_sha512(sha512s) if sha512s else {}
        pack = write_client_pack(
            server,
            version_id=self.clock.now().isoformat(),
            loader_version=loader_version,
            jars=jars,
            hosted={sha512: match.file for sha512, match in matches.items()},
        )
        # Closed with this stream: ``async for`` does not forward a close, and
        # the zip may hold a jar's blob open.
        async with aclosing(
            stream_zip(self.cache, pack.embedded, [(INDEX_FILENAME, pack.index)])
        ) as archive:
            async for chunk in archive:
                yield chunk
