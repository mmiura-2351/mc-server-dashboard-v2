"""Read the manifest facts of plugin rows again that another parser wrote.

A row stores what the manifest parser made of its jar at ingest, so a fix of the parser
reaches no installed plugin by itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging

from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.manifest_parser_digest import (
    MANIFEST_PARSER,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.domain.errors import (
    PluginCacheBlobNotFoundError,
    PluginCacheStorageUnavailableError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.plugin import (
    ServerPlugin,
    current_working_set_path,
    modrinth_loader_for_server_type,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId

_LOG = logging.getLogger(__name__)


class PluginFactsRefresh:
    """The background pass that reads stale manifest facts again from the jars.

    One per process, on app state, with a unit of work of its own: a single task takes
    the servers in turn, one jar at a time. The API's start asks for every server with
    a stale row, and an import or a restore for its own. A server whose pass fails is
    logged and keeps its stale rows for the next one, as does a row whose jar is missing
    or cannot be read. ``aclose`` cancels the pass, at shutdown.

    ``side`` is not read again: Modrinth or a user can have set it.
    """

    def __init__(
        self, *, uow: UnitOfWork, file_store: FileStore, cache: PluginCacheStore | None
    ) -> None:
        self._uow = uow
        self._file_store = file_store
        self._cache = cache
        # The servers to do, a dict for its order. ``None`` looks up every server with
        # a stale row.
        self._pending: dict[ServerId | None, None] = {}
        self._task: asyncio.Task[None] | None = None

    def start(self, server_id: ServerId | None = None) -> None:
        self._pending[server_id] = None
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        try:
            while self._pending:
                server_id = next(iter(self._pending))
                del self._pending[server_id]
                try:
                    if server_id is None:
                        async with self._uow:
                            stale = await self._uow.plugins.servers_with_facts_not_by(
                                MANIFEST_PARSER
                            )
                        self._pending.update(dict.fromkeys(stale))
                    else:
                        await self._refresh(server_id)
                except Exception:  # noqa: BLE001 - the rows stay stale for a later pass
                    _LOG.exception(
                        "could not read plugin manifests again (server %s)",
                        server_id.value if server_id is not None else "lookup",
                    )
        finally:
            # No await since the last look at ``_pending``, so a later start makes a
            # task of its own.
            self._task = None

    async def _refresh(self, server_id: ServerId) -> None:
        async with self._uow:
            server = await self._uow.servers.get_by_id(server_id)
            plugins = await self._uow.plugins.list_for_server(server_id)
        if server is None:
            return
        read = missing = 0
        for plugin in plugins:
            if plugin.manifest_parser == MANIFEST_PARSER or plugin.previous is not None:
                continue
            jar = await self._jar(server.community_id, plugin)
            if jar is None:
                missing += 1
                continue
            manifest = await run_archive_validation(
                parse_manifest_at_ingest,
                jar,
                loader=modrinth_loader_for_server_type(server.server_type),
            )
            plugin.mod_identifier = manifest.mod_identifier or None
            plugin.provides = manifest.provides
            plugin.aliases = manifest.aliases
            plugin.provided_versions = manifest.provided_versions
            plugin.dependencies = manifest.dependencies
            plugin.mc_versions = manifest.mc_versions
            plugin.mod_sides = manifest.mod_sides
            plugin.manifest_parser = manifest.parser
            async with self._uow:
                await self._uow.plugins.update_manifest_facts(plugin)
                await self._uow.commit()
            read += 1
        if read or missing:
            _LOG.log(
                logging.WARNING if missing else logging.INFO,
                "read the manifests of %d plugins again; %d keep what an older parser "
                "read, as their jar is missing or cannot be read",
                read,
                missing,
                extra={"server_id": str(server_id.value)},
            )

    async def _jar(
        self, community_id: CommunityId, plugin: ServerPlugin
    ) -> bytes | None:
        """The row's jar, from the plugin cache or else the server's files."""

        if self._cache is not None and plugin.sha256 is not None:
            try:
                return b"".join(
                    [chunk async for chunk in self._cache.open(plugin.sha256)]
                )
            except (PluginCacheBlobNotFoundError, PluginCacheStorageUnavailableError):
                pass  # a damaged blob breaks off part way, at every read
        path = current_working_set_path(plugin)
        if path is None:
            return None
        try:
            jar = await self._file_store.read_file(
                community_id=community_id, server_id=plugin.server_id, rel_path=path
            )
        except (ServerFileNotFoundError, ServerFileStorageUnavailableError):
            return None
        digest = await asyncio.to_thread(hashlib.sha512, jar)
        return jar if digest.hexdigest() == plugin.checksum_sha512 else None
