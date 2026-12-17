"""Catalog-backed adapter for the servers :class:`LoaderVersions` seam.

Binds the Port to the global version catalog (an adapter-layer composition
across bounded contexts, as :mod:`.version_validator` does). It runs the same
resolve a start runs, with the same retry and last-good cache, and answers with
the loader version of the resolved JAR.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.loader_versions import LoaderVersions
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError,
    UnsupportedServerTypeError,
)
from mc_server_dashboard_api.versions.domain.catalog import VersionCatalog
from mc_server_dashboard_api.versions.domain.errors import VersionError
from mc_server_dashboard_api.versions.domain.value_objects import ServerType


@dataclass(frozen=True)
class CatalogLoaderVersions(LoaderVersions):
    """The loader version the version catalog resolves for a server."""

    catalog: VersionCatalog

    async def current(self, *, server_type: str, mc_version: str) -> str:
        try:
            source = await self.catalog.resolve(ServerType(server_type), mc_version)
        except VersionError as exc:
            # Translate the versions-domain error so the edge maps it to a 503
            # without importing the versions domain.
            raise CatalogUnavailableError(str(exc)) from exc
        if source.loader_version is None:
            raise UnsupportedServerTypeError(f"{server_type} runs no mod loader")
        return source.loader_version
