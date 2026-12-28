"""Tests for the shared catalog SSRF helper.

Thin coverage for the catalog-specific wrapping logic — allowlist rejection
and redirect-vs-initial error messages. The underlying IP validation is
exercised in ``tests/versions/test_ssrf_guard.py``.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable

import httpx2
import pytest

from mc_server_dashboard_api.servers.adapters.catalog_router import RoutingCatalog
from mc_server_dashboard_api.servers.adapters.catalog_ssrf import (
    next_logical_url,
    pin_download_url,
)
from mc_server_dashboard_api.servers.adapters.geysermc_catalog import GeyserMcCatalog
from mc_server_dashboard_api.servers.adapters.modrinth_catalog import ModrinthCatalog
from mc_server_dashboard_api.servers.domain.catalog_provider import CatalogProvider
from mc_server_dashboard_api.servers.domain.errors import CatalogUpstreamFailedError
from mc_server_dashboard_api.versions.adapters import ssrf_guard

_ALLOWED = frozenset({"cdn.example.com"})
_ROUTER = RoutingCatalog(default=ModrinthCatalog(), geyser=GeyserMcCatalog())


async def test_pin_rejects_non_https() -> None:
    with pytest.raises(CatalogUpstreamFailedError, match="HTTPS"):
        await pin_download_url("http://cdn.example.com/f.jar", _ALLOWED)


async def test_pin_rejects_disallowed_host() -> None:
    with pytest.raises(CatalogUpstreamFailedError, match="host not allowed"):
        await pin_download_url("https://evil.example.com/f.jar", _ALLOWED)


async def test_pin_redirect_non_https_message() -> None:
    """redirect=True uses the redirect-specific error prefix."""
    with pytest.raises(CatalogUpstreamFailedError, match="redirect to non-HTTPS"):
        await pin_download_url("http://cdn.example.com/f.jar", _ALLOWED, redirect=True)


async def test_pin_redirect_disallowed_host_message() -> None:
    """redirect=True uses the redirect-specific error prefix."""
    with pytest.raises(CatalogUpstreamFailedError, match="redirect to disallowed host"):
        await pin_download_url(
            "https://evil.example.com/f.jar", _ALLOWED, redirect=True
        )


@pytest.mark.parametrize("authority", ["{host}:99999", "[{host}"])
@pytest.mark.parametrize(
    ("catalog", "host"),
    [
        (ModrinthCatalog(), "cdn.modrinth.com"),
        (GeyserMcCatalog(), "download.geysermc.org"),
        # What the app downloads through: it reads the host to pick the catalog.
        (_ROUTER, "cdn.modrinth.com"),
        (_ROUTER, "download.geysermc.org"),
    ],
)
async def test_malformed_download_url_is_an_upstream_failure(
    catalog: CatalogProvider, host: str, authority: str
) -> None:
    with pytest.raises(CatalogUpstreamFailedError, match="malformed URL"):
        await catalog.download_file(f"https://{authority.format(host=host)}/f.jar")


@pytest.mark.parametrize(
    "fetch",
    [
        lambda: ModrinthCatalog().list_versions("x"),
        lambda: ModrinthCatalog().download_file("https://cdn.modrinth.com/f.jar"),
        lambda: GeyserMcCatalog().list_versions("geysermc-floodgate", loader="paper"),
        lambda: GeyserMcCatalog().download_file("https://download.geysermc.org/f.jar"),
    ],
)
async def test_undecodable_body_is_an_upstream_failure(
    monkeypatch: pytest.MonkeyPatch, fetch: Callable[[], Awaitable[object]]
) -> None:
    async def public(_host: str) -> list[str]:
        return ["93.184.216.34"]

    def corrupt(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=httpx2.ByteStream(b"not gzip"),
        )

    client = functools.partial(
        httpx2.AsyncClient, transport=httpx2.MockTransport(corrupt)
    )
    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", public)
    monkeypatch.setattr(httpx2, "AsyncClient", client)

    with pytest.raises(CatalogUpstreamFailedError, match="decompressing"):
        await fetch()


def test_next_logical_url_rejects_a_malformed_location() -> None:
    with pytest.raises(CatalogUpstreamFailedError, match="malformed redirect"):
        next_logical_url("https://[cdn.example.com/b", "https://cdn.example.com/a")


def test_next_logical_url_absolute() -> None:
    result = next_logical_url(
        "https://other.example.com/b", "https://cdn.example.com/a"
    )
    assert result == "https://other.example.com/b"


def test_next_logical_url_relative() -> None:
    result = next_logical_url("/new/path", "https://cdn.example.com/old/path")
    assert result == "https://cdn.example.com/new/path"
