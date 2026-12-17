"""The servers-side view of the loader build a start would run (issue #4990).

``CatalogLoaderVersions`` answers with the loader version the version catalog's
resolve picks, which is the one the server's next start installs.
"""

from __future__ import annotations

import pytest

from mc_server_dashboard_api.servers.adapters.loader_versions import (
    CatalogLoaderVersions,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError,
)
from mc_server_dashboard_api.versions.adapters.composite import CompositeCatalog
from mc_server_dashboard_api.versions.adapters.fabric import (
    _INSTALLER_URL,
    _LOADER_URL,
    FabricCatalog,
    _loader_for_game_url,
)
from mc_server_dashboard_api.versions.adapters.forge import (
    _METADATA_URL,
    _PROMOTIONS_URL,
    ForgeCatalog,
    _installer_sha1_url,
)
from mc_server_dashboard_api.versions.domain.value_objects import ServerType
from tests.versions.fakes import FakeDocumentFetcher, FakeJsonFetcher

_FABRIC = {
    _loader_for_game_url("1.21.1"): [{"loader": {"version": "0.16.5"}}],
    _LOADER_URL: [
        {"version": "0.16.6", "stable": False},
        {"version": "0.16.5", "stable": True},
    ],
    _INSTALLER_URL: [{"version": "1.0.1", "stable": True}],
}
_FORGE_METADATA = """<?xml version="1.0" encoding="UTF-8"?>
<metadata><versioning><versions>
  <version>1.20.1-47.4.10</version>
  <version>1.20.1-47.4.0</version>
</versions></versioning></metadata>
"""


def _loader_versions(
    *, fabric_not_found: set[str] | None = None
) -> CatalogLoaderVersions:
    catalog = CompositeCatalog(
        by_type={
            ServerType.FABRIC: FabricCatalog(
                fetcher=FakeJsonFetcher(_FABRIC, not_found_urls=fabric_not_found)
            ),
            ServerType.FORGE: ForgeCatalog(
                fetcher=FakeDocumentFetcher(
                    texts={
                        _METADATA_URL: _FORGE_METADATA,
                        _installer_sha1_url("1.20.1-47.4.0"): "a" * 40,
                    },
                    payloads={
                        _PROMOTIONS_URL: {
                            "promos": {
                                "1.20.1-latest": "47.4.10",
                                "1.20.1-recommended": "47.4.0",
                            }
                        }
                    },
                )
            ),
        }
    )
    return CatalogLoaderVersions(catalog=catalog)


@pytest.mark.parametrize(
    ("server_type", "mc_version", "loader"),
    [("fabric", "1.21.1", "0.16.5"), ("forge", "1.20.1", "47.4.0")],
)
async def test_current_is_the_loader_the_catalog_resolves(
    server_type: str, mc_version: str, loader: str
) -> None:
    """The newest stable Fabric loader; Forge's recommended build, bare."""
    current = await _loader_versions().current(
        server_type=server_type, mc_version=mc_version
    )

    assert current == loader


async def test_an_unavailable_catalog_is_the_servers_catalog_unavailable() -> None:
    """The loader listing is gone, so the Fabric source is unusable (#4378)."""
    loader_versions = _loader_versions(fabric_not_found={_LOADER_URL})

    with pytest.raises(CatalogUnavailableError):
        await loader_versions.current(server_type="fabric", mc_version="1.21.1")
