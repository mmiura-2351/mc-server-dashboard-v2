"""A listing answers from a fresh cache entry, without the source (issue #4097).

The real catalogs over the real :class:`RetryCachingFetcher`, for every server
type: the version list and the create path's validation both read the listing.
A listing the catalog cannot read, fetched by a refresh or a resolve, does not
replace the entry (issue #4315). Nor does a listing that lists nothing (#4392).
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from mc_server_dashboard_api.servers.adapters.version_validator import (
    CatalogVersionValidator,
)
from mc_server_dashboard_api.versions.adapters.composite import CompositeCatalog
from mc_server_dashboard_api.versions.adapters.fabric import (
    _GAME_URL,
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
from mc_server_dashboard_api.versions.adapters.neoforge import (
    _METADATA_URL as _NEOFORGE_METADATA_URL,
)
from mc_server_dashboard_api.versions.adapters.neoforge import (
    NeoForgeCatalog,
    _installer_url,
)
from mc_server_dashboard_api.versions.adapters.paper import _BASE, PaperCatalog
from mc_server_dashboard_api.versions.adapters.retry_cache import RetryCachingFetcher
from mc_server_dashboard_api.versions.adapters.vanilla import (
    _MANIFEST_URL,
    VanillaCatalog,
)
from mc_server_dashboard_api.versions.application.list_versions import ListVersions
from mc_server_dashboard_api.versions.domain.errors import VersionError
from mc_server_dashboard_api.versions.domain.value_objects import ServerType
from tests.versions.fakes import FakeDocumentFetcher, GatedDocumentFetcher

_TEXTS = {
    _METADATA_URL: "<metadata><versioning><versions>"
    "<version>1.21.1-52.0.1</version></versions></versioning></metadata>",
    _NEOFORGE_METADATA_URL: "<metadata><versioning><versions>"
    "<version>21.1.77</version></versions></versioning></metadata>",
}
_PAYLOADS: dict[str, object] = {
    _MANIFEST_URL: {"versions": [{"id": "1.21.1", "type": "release"}]},
    f"{_BASE}/versions": {"versions": [{"version": {"id": "1.21.1"}}]},
    _GAME_URL: [{"version": "1.21.1", "stable": True}],
}


def _catalog(fetcher: RetryCachingFetcher) -> CompositeCatalog:
    return CompositeCatalog(
        by_type={
            ServerType.VANILLA: VanillaCatalog(fetcher=fetcher),
            ServerType.PAPER: PaperCatalog(fetcher=fetcher),
            ServerType.FABRIC: FabricCatalog(fetcher=fetcher),
            ServerType.FORGE: ForgeCatalog(fetcher=fetcher),
            ServerType.NEOFORGE: NeoForgeCatalog(fetcher=fetcher),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("server_type", list(ServerType))
async def test_fresh_listing_does_not_wait_for_the_source(
    server_type: ServerType,
) -> None:
    source = GatedDocumentFetcher(texts=dict(_TEXTS), payloads=dict(_PAYLOADS))
    fetcher = RetryCachingFetcher(inner=source)
    catalog = _catalog(fetcher)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("server_type", list(ServerType))
@pytest.mark.parametrize("reader", ["listing", "resolve"])
async def test_a_malformed_answer_keeps_the_listing(
    server_type: ServerType, reader: str
) -> None:
    texts = dict(_TEXTS)
    payloads = dict(_PAYLOADS)
    fetcher = RetryCachingFetcher(
        inner=FakeDocumentFetcher(texts=texts, payloads=payloads)
    )
    catalog = _catalog(fetcher)
    list_versions = ListVersions(catalog=catalog)
    validator = CatalogVersionValidator(catalog=catalog)
    offered = await list_versions(server_type=server_type)  # primes the cache

    # The source answers once with a 200 that no catalog can read, then recovers.
    for url in texts:
        texts[url] = "<html><body>maintenance"
    for url in payloads:
        payloads[url] = {"versions": "maintenance"}
    if reader == "listing":
        # Served from the cache; the refresh it starts gets the malformed body.
        assert await list_versions(server_type=server_type) == offered
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    else:
        # A start asks the source first.
        with pytest.raises(VersionError):
            await catalog.resolve(server_type, "1.21.1")
    texts.update(_TEXTS)
    payloads.update(_PAYLOADS)

    assert await list_versions(server_type=server_type) == offered
    await validator.validate(server_type=server_type.value, version="1.21.1")
    await fetcher.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_type", "url", "listing"),
    [
        pytest.param(
            ServerType.VANILLA,
            _MANIFEST_URL,
            {
                "versions": [
                    {"id": "1.21.1", "type": "release"},
                    {"type": "release"},
                    {"id": None, "type": "release"},
                    {"id": 5, "type": "release"},
                    {"id": "", "type": "release"},
                ]
            },
            id="vanilla",
        ),
        pytest.param(
            ServerType.PAPER,
            f"{_BASE}/versions",
            {
                "versions": [
                    {"version": {"id": "1.21.1"}},
                    {"version": {}},
                    {"version": {"id": None}},
                    {"version": {"id": 5}},
                    {"version": {"id": ""}},
                ]
            },
            id="paper",
        ),
        pytest.param(
            ServerType.FABRIC,
            _GAME_URL,
            [
                {"version": "1.21.1", "stable": True},
                {"stable": True},
                {"version": None, "stable": True},
                {"version": 5, "stable": True},
                {"version": "", "stable": True},
            ],
            id="fabric",
        ),
    ],
)
async def test_an_entry_whose_id_is_not_a_non_empty_string_is_skipped(
    server_type: ServerType, url: str, listing: object
) -> None:
    """An id missing (#4739), null, numeric or empty is never offered (#4863)."""
    fetcher = RetryCachingFetcher(
        inner=FakeDocumentFetcher(texts={}, payloads={url: listing})
    )
    catalog = _catalog(fetcher)

    offered = await ListVersions(catalog=catalog)(server_type=server_type)
    assert [ref.version for ref in offered] == ["1.21.1"]
    await CatalogVersionValidator(catalog=catalog).validate(
        server_type=server_type.value, version="1.21.1"
    )
    await fetcher.aclose()


_DETAIL_URL = "https://piston-meta.example/1.21.1.json"
# Every document a resolve of 1.21.1 reads, beside the listings above.
_RESOLVE_TEXTS = {
    _installer_sha1_url("1.21.1-52.0.1"): "a" * 40,
    f"{_installer_url('21.1.77')}.sha256": "d" * 64,
}
_RESOLVE_PAYLOADS: dict[str, object] = {
    _MANIFEST_URL: {
        "versions": [{"id": "1.21.1", "type": "release", "url": _DETAIL_URL}]
    },
    _DETAIL_URL: {"downloads": {"server": {"url": "https://x/s.jar", "sha1": "b"}}},
    f"{_BASE}/versions/1.21.1/builds/latest": {
        "downloads": {
            "server:default": {"url": "https://x/p.jar", "checksums": {"sha256": "c"}}
        }
    },
    _loader_for_game_url("1.21.1"): [{"loader": {"version": "0.16.0"}}],
    _LOADER_URL: [{"version": "0.16.0", "stable": True}],
    _INSTALLER_URL: [{"version": "1.0.1", "stable": True}],
    _PROMOTIONS_URL: {"promos": {"1.21.1-recommended": "52.0.1"}},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_type", "url", "empty"),
    [
        pytest.param(ServerType.VANILLA, _MANIFEST_URL, {"versions": []}, id="vanilla"),
        # Entries that the listing drops all count as nothing listed (#4864).
        pytest.param(
            ServerType.VANILLA,
            _MANIFEST_URL,
            {
                "versions": [
                    {"id": "24w14a", "type": "snapshot"},
                    {"type": "release"},
                    {"id": "", "type": "release"},
                    {"id": "1.2.4", "type": "release"},
                ]
            },
            id="vanilla-all-filtered",
        ),
        pytest.param(
            ServerType.PAPER, f"{_BASE}/versions", {"versions": []}, id="paper"
        ),
        pytest.param(ServerType.FABRIC, _GAME_URL, [], id="fabric-game"),
        pytest.param(
            ServerType.FABRIC,
            _GAME_URL,
            [{"version": "24w14a", "stable": False}, {"stable": True}],
            id="fabric-game-all-filtered",
        ),
        pytest.param(ServerType.FABRIC, _LOADER_URL, [], id="fabric-loader"),
        pytest.param(ServerType.FABRIC, _INSTALLER_URL, [], id="fabric-installer"),
        pytest.param(
            ServerType.FORGE,
            _METADATA_URL,
            "<metadata><versioning/></metadata>",
            id="forge-metadata",
        ),
        pytest.param(
            ServerType.FORGE,
            _METADATA_URL,
            "<metadata><versioning><versions>"
            "<version>1.4.7-6.6.2.534</version>"
            "<version>1.7.10_pre4-10.12.2.1139-prerelease</version>"
            "</versions></versioning></metadata>",
            id="forge-metadata-all-filtered",
        ),
        pytest.param(
            ServerType.FORGE, _PROMOTIONS_URL, {"promos": {}}, id="forge-promotions"
        ),
        pytest.param(
            ServerType.NEOFORGE,
            _NEOFORGE_METADATA_URL,
            "<metadata><versioning/></metadata>",
            id="neoforge-metadata",
        ),
        pytest.param(
            ServerType.NEOFORGE,
            _NEOFORGE_METADATA_URL,
            "<metadata><versioning><versions>"
            "<version>26.1.0.0-alpha.1+snapshot-1</version>"
            "<version>0.25w14craftmine.5-beta</version>"
            "</versions></versioning></metadata>",
            id="neoforge-metadata-all-filtered",
        ),
    ],
)
async def test_an_empty_answer_keeps_the_listing(
    server_type: ServerType, url: str, empty: object
) -> None:
    texts = {**_TEXTS, **_RESOLVE_TEXTS}
    payloads = {**_PAYLOADS, **_RESOLVE_PAYLOADS}
    source = FakeDocumentFetcher(texts=texts, payloads=payloads)
    fetcher = RetryCachingFetcher(inner=source)
    catalog = _catalog(fetcher)
    list_versions = ListVersions(catalog=catalog)
    offered = await list_versions(server_type=server_type)  # primes the cache
    resolved = await catalog.resolve(server_type, "1.21.1")  # and its listings

    # The source answers one listing with a 200 that lists nothing. A listing's
    # refresh and a start's own read both get it.
    if isinstance(empty, str):
        texts[url] = empty
    else:
        payloads[url] = empty
    assert await list_versions(server_type=server_type) == offered
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    with contextlib.suppress(VersionError):
        await catalog.resolve(server_type, "1.21.1")

    source.fail = True  # from here on every answer comes from the cache
    assert await list_versions(server_type=server_type) == offered
    assert await catalog.resolve(server_type, "1.21.1") == resolved
    await fetcher.aclose()
