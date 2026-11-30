"""A listing answers from a fresh cache entry, without the source (issue #4097).

The real catalogs over the real :class:`RetryCachingFetcher`, for every server
type: the version list and the create path's validation both read the listing.
"""

from __future__ import annotations

import asyncio

import pytest

from mc_server_dashboard_api.servers.adapters.version_validator import (
    CatalogVersionValidator,
)
from mc_server_dashboard_api.versions.adapters.composite import CompositeCatalog
from mc_server_dashboard_api.versions.adapters.fabric import _GAME_URL, FabricCatalog
from mc_server_dashboard_api.versions.adapters.forge import (
    _METADATA_URL,
    ForgeCatalog,
)
from mc_server_dashboard_api.versions.adapters.paper import _BASE, PaperCatalog
from mc_server_dashboard_api.versions.adapters.retry_cache import RetryCachingFetcher
from mc_server_dashboard_api.versions.adapters.vanilla import (
    _MANIFEST_URL,
    VanillaCatalog,
)
from mc_server_dashboard_api.versions.application.list_versions import ListVersions
from mc_server_dashboard_api.versions.domain.value_objects import ServerType
from tests.versions.fakes import GatedDocumentFetcher


@pytest.mark.asyncio
@pytest.mark.parametrize("server_type", list(ServerType))
async def test_fresh_listing_does_not_wait_for_the_source(
    server_type: ServerType,
) -> None:
    source = GatedDocumentFetcher(
        texts={
            _METADATA_URL: "<metadata><versioning><versions>"
            "<version>1.21.1-52.0.1</version></versions></versioning></metadata>"
        },
        payloads={
            _MANIFEST_URL: {"versions": [{"id": "1.21.1", "type": "release"}]},
            f"{_BASE}/versions": {"versions": [{"version": {"id": "1.21.1"}}]},
            _GAME_URL: [{"version": "1.21.1", "stable": True}],
        },
    )
    fetcher = RetryCachingFetcher(inner=source)
    catalog = CompositeCatalog(
        by_type={
            ServerType.VANILLA: VanillaCatalog(fetcher=fetcher),
            ServerType.PAPER: PaperCatalog(fetcher=fetcher),
            ServerType.FABRIC: FabricCatalog(fetcher=fetcher),
            ServerType.FORGE: ForgeCatalog(fetcher=fetcher),
        }
    )
    list_versions = ListVersions(catalog=catalog)
    validator = CatalogVersionValidator(catalog=catalog)
    offered = await list_versions(server_type=server_type)  # primes the cache
    assert [ref.version for ref in offered] == ["1.21.1"]

    source.gate.clear()  # from here on the source never answers
    async with asyncio.timeout(10):
        assert await list_versions(server_type=server_type) == offered
        await validator.validate(server_type=server_type.value, version="1.21.1")

    await fetcher.aclose()  # ends the refresh, which still waits for the source
    assert asyncio.all_tasks() == {asyncio.current_task()}
