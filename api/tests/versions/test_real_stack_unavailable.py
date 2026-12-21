"""Real-stack source-down behaviour: typed errors, never a bare 500 (FR-VER-2).

These tests drive the REAL :class:`RetryCachingFetcher` + real catalog adapter over
a failing fetcher (a cold cache plus a down source) — no fake raising
``CatalogUnavailableError`` directly. They assert every consumer of the catalog
boundary sees a typed error rather than a bare ``FetchError`` leaking out as a 500:

- the ``GET /versions/{type}`` endpoint -> 503 ``catalog_unavailable``
- the start path's ``JarProvisioner`` -> ``JarProvisioningError`` (-> 503
  ``jar_unavailable`` at the edge)
- the create path's ``VersionValidator`` -> ``CatalogUnavailableError`` (-> 503
  ``catalog_unavailable`` at the edge)

A 404 on a type's listing URL with a cold cache is the same case for the listing
and the create path: the source is unusable, not a version unknown (issue #4316).
So is a 404 on a listing URL that ``resolve`` reads for the start path (#4378).
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.dependencies import (
    get_current_user,
    get_version_catalog,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.adapters.jar_provisioner import (
    CatalogJarProvisioner,
)
from mc_server_dashboard_api.servers.adapters.version_validator import (
    CatalogVersionValidator,
)
from mc_server_dashboard_api.servers.domain.jar_provisioner import JarProvisioningError
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError as ServersCatalogUnavailableError,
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
)
from mc_server_dashboard_api.versions.adapters.neoforge import (
    _METADATA_URL as _NEOFORGE_METADATA_URL,
)
from mc_server_dashboard_api.versions.adapters.neoforge import NeoForgeCatalog
from mc_server_dashboard_api.versions.adapters.paper import _BASE, PaperCatalog
from mc_server_dashboard_api.versions.adapters.retry_cache import RetryCachingFetcher
from mc_server_dashboard_api.versions.adapters.vanilla import (
    _MANIFEST_URL,
    VanillaCatalog,
)
from mc_server_dashboard_api.versions.application.ensure_jar import EnsureJar
from mc_server_dashboard_api.versions.domain.errors import CatalogUnavailableError
from mc_server_dashboard_api.versions.domain.fetcher import FetchNotFoundError
from mc_server_dashboard_api.versions.domain.value_objects import ServerType
from tests.identity.fakes import make_user
from tests.versions.fakes import FakeDocumentFetcher, FakeJarPool, FakeJsonFetcher


async def _no_sleep(_: float) -> None:
    return None


def _down_catalog() -> CompositeCatalog:
    """A real catalog whose real retry+cache wrapper sits over a down source."""

    # ``fail=True`` makes every upstream fetch raise FetchError, so with an empty
    # cache the real RetryCachingFetcher exhausts its budget and must translate the
    # failure at its choke point.
    inner = FakeJsonFetcher({}, fail=True)
    fetcher = RetryCachingFetcher(inner=inner, attempts=2, sleep=_no_sleep)
    return CompositeCatalog(
        by_type={ServerType.VANILLA: VanillaCatalog(fetcher=fetcher)}
    )


def _listing_not_found_catalog() -> CompositeCatalog:
    """Real catalogs whose real wrapper gets a 404 on every type's listing URL."""

    inner = FakeJsonFetcher(
        {},
        not_found_urls={
            _MANIFEST_URL,
            f"{_BASE}/versions",
            _GAME_URL,
            _METADATA_URL,
            _NEOFORGE_METADATA_URL,
        },
    )
    fetcher = RetryCachingFetcher(inner=inner, attempts=2, sleep=_no_sleep)
    return CompositeCatalog(
        by_type={
            ServerType.VANILLA: VanillaCatalog(fetcher=fetcher),
            ServerType.PAPER: PaperCatalog(fetcher=fetcher),
            ServerType.FABRIC: FabricCatalog(fetcher=fetcher),
            ServerType.FORGE: ForgeCatalog(fetcher=fetcher),
            ServerType.NEOFORGE: NeoForgeCatalog(fetcher=fetcher),
        }
    )


def _malformed_listing_catalog() -> CompositeCatalog:
    """Real catalogs whose real wrapper gets a wrong-shape 200 on every listing URL."""

    inner = FakeDocumentFetcher(
        texts={_METADATA_URL: "not a listing", _NEOFORGE_METADATA_URL: "not a listing"},
        payloads={
            _MANIFEST_URL: "not a listing",
            f"{_BASE}/versions": "not a listing",
            _GAME_URL: "not a listing",
        },
    )
    fetcher = RetryCachingFetcher(inner=inner, attempts=2, sleep=_no_sleep)
    return CompositeCatalog(
        by_type={
            ServerType.VANILLA: VanillaCatalog(fetcher=fetcher),
            ServerType.PAPER: PaperCatalog(fetcher=fetcher),
            ServerType.FABRIC: FabricCatalog(fetcher=fetcher),
            ServerType.FORGE: ForgeCatalog(fetcher=fetcher),
            ServerType.NEOFORGE: NeoForgeCatalog(fetcher=fetcher),
        }
    )


def _fake_user() -> User:
    return make_user()


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _client(catalog: Callable[[], CompositeCatalog] = _down_catalog) -> TestClient:
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_version_catalog] = catalog
    app.dependency_overrides[get_current_user] = _fake_user
    return TestClient(app)


def test_versions_endpoint_is_503_when_source_down_cold_cache() -> None:
    client = _client()
    with client:
        resp = client.get("/api/versions/vanilla")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "catalog_unavailable"


@pytest.mark.parametrize("server_type", list(ServerType))
def test_versions_endpoint_is_503_when_listing_404s_cold_cache(
    server_type: ServerType,
) -> None:
    client = _client(_listing_not_found_catalog)
    with client:
        resp = client.get(f"/api/versions/{server_type.value}")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "catalog_unavailable"


@pytest.mark.parametrize("server_type", list(ServerType))
def test_versions_endpoint_is_503_when_listing_is_malformed_cold_cache(
    server_type: ServerType,
) -> None:
    # The create validator answers the same case with 503 (issue #4509).
    client = _client(_malformed_listing_catalog)
    with client:
        resp = client.get(f"/api/versions/{server_type.value}")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "catalog_unavailable"


@pytest.mark.asyncio
async def test_start_jar_provisioner_raises_typed_error_when_source_down() -> None:
    from mc_server_dashboard_api.versions.adapters.http_jar_fetcher import (
        HttpxJarFetcher,
    )

    ensure = EnsureJar(
        catalog=_down_catalog(), fetcher=HttpxJarFetcher(), pool=FakeJarPool()
    )
    provisioner = CatalogJarProvisioner(ensure_jar=ensure)
    with pytest.raises(JarProvisioningError):
        await provisioner.ensure(
            server_type="vanilla", version="1.21.1", known_key=None
        )


@pytest.mark.asyncio
async def test_create_validator_raises_typed_error_when_source_down() -> None:
    validator = CatalogVersionValidator(catalog=_down_catalog())
    with pytest.raises(ServersCatalogUnavailableError):
        await validator.validate(server_type="vanilla", version="1.21.1")


@pytest.mark.asyncio
@pytest.mark.parametrize("server_type", list(ServerType))
async def test_create_validator_raises_typed_error_when_listing_404s(
    server_type: ServerType,
) -> None:
    # The create edge answers this error with 503 catalog_unavailable
    # (test_server_endpoints.py::test_create_catalog_unavailable_is_503).
    validator = CatalogVersionValidator(catalog=_listing_not_found_catalog())
    with pytest.raises(ServersCatalogUnavailableError):
        await validator.validate(server_type=server_type.value, version="1.21.1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_type", "listing_url"),
    [
        (ServerType.VANILLA, _MANIFEST_URL),
        (ServerType.FABRIC, _LOADER_URL),
        (ServerType.FABRIC, _INSTALLER_URL),
        (ServerType.FORGE, _METADATA_URL),
        (ServerType.FORGE, _PROMOTIONS_URL),
        (ServerType.NEOFORGE, _NEOFORGE_METADATA_URL),
    ],
)
async def test_resolve_raises_catalog_unavailable_when_listing_404s_cold_cache(
    server_type: ServerType, listing_url: str
) -> None:
    # Every document before the listing URL is served, so resolve reaches it.
    inner = FakeDocumentFetcher(
        texts={
            _METADATA_URL: (
                "<metadata><versioning><versions>"
                "<version>1.21.1-52.0.0</version>"
                "</versions></versioning></metadata>"
            )
        },
        payloads={
            _loader_for_game_url("1.21.1"): [{"loader": {"version": "0.16.0"}}],
            _LOADER_URL: [{"version": "0.16.0", "stable": True}],
        },
        not_found_urls={listing_url},
    )
    fetcher = RetryCachingFetcher(inner=inner, attempts=2, sleep=_no_sleep)
    catalog = CompositeCatalog(
        by_type={
            ServerType.VANILLA: VanillaCatalog(fetcher=fetcher),
            ServerType.FABRIC: FabricCatalog(fetcher=fetcher),
            ServerType.FORGE: ForgeCatalog(fetcher=fetcher),
            ServerType.NEOFORGE: NeoForgeCatalog(fetcher=fetcher),
        }
    )
    with pytest.raises(CatalogUnavailableError) as excinfo:
        await catalog.resolve(server_type, "1.21.1")
    assert isinstance(excinfo.value.__cause__, FetchNotFoundError)
