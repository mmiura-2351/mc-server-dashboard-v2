"""Tests for the shared catalog SSRF helper.

Thin coverage for the catalog-specific wrapping logic — allowlist rejection
and redirect-vs-initial error messages. The underlying IP validation is
exercised in ``tests/versions/test_ssrf_guard.py``.
"""

from __future__ import annotations

import pytest

from mc_server_dashboard_api.servers.adapters.catalog_ssrf import (
    next_logical_url,
    pin_download_url,
)
from mc_server_dashboard_api.servers.adapters.geysermc_catalog import GeyserMcCatalog
from mc_server_dashboard_api.servers.adapters.modrinth_catalog import ModrinthCatalog
from mc_server_dashboard_api.servers.domain.errors import CatalogUpstreamFailedError

_ALLOWED = frozenset({"cdn.example.com"})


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
    ],
)
async def test_malformed_download_url_is_an_upstream_failure(
    catalog: ModrinthCatalog | GeyserMcCatalog, host: str, authority: str
) -> None:
    with pytest.raises(CatalogUpstreamFailedError, match="malformed URL"):
        await catalog.download_file(f"https://{authority.format(host=host)}/f.jar")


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
