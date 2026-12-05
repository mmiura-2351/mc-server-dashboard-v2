"""Outbound HTTP clients ignore proxy environment variables (issue #3329).

The platform does not support an outbound proxy. The catalog fetchers connect
directly to the SSRF-validated IP, the path the guard and its tests verify. The
path through a proxy is untested, and httpcore2 2.13.1 changed how
``sni_hostname`` is handled over an HTTP proxy. Every outbound client is
therefore built with ``trust_env=False`` (CONFIGURATION.md Section 2).

Each case sets ``HTTPS_PROXY`` and records which transport serves the request:
it must be the direct one (no proxy), never a proxy transport. No socket is
opened; the transport's send is replaced by a canned response.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest

from mc_server_dashboard_api.servers.adapters.geysermc_catalog import GeyserMcCatalog
from mc_server_dashboard_api.servers.adapters.modrinth_catalog import ModrinthCatalog
from mc_server_dashboard_api.versions.adapters import ssrf_guard
from mc_server_dashboard_api.versions.adapters.http_fetcher import HttpxJsonFetcher
from mc_server_dashboard_api.versions.adapters.http_jar_fetcher import HttpxJarFetcher

_CASES: dict[str, Callable[[], Awaitable[object]]] = {
    "versions-get_json": lambda: HttpxJsonFetcher().get_json(
        "https://example.test/manifest.json"
    ),
    "versions-get_text": lambda: HttpxJsonFetcher().get_text(
        "https://example.test/maven-metadata.xml"
    ),
    "versions-jar": lambda: HttpxJarFetcher().fetch("https://example.test/s.jar"),
    "modrinth-metadata": lambda: ModrinthCatalog()._get_json("/project/x"),
    "modrinth-download": lambda: ModrinthCatalog().download_file(
        "https://cdn.modrinth.com/data/x.jar"
    ),
    "geysermc-metadata": lambda: GeyserMcCatalog()._get_json("/projects/x"),
    "geysermc-download": lambda: GeyserMcCatalog().download_file(
        "https://download.geysermc.org/x.jar"
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_CASES))
async def test_https_proxy_env_is_ignored(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")

    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)

    served_by_proxy: list[object] = []
    real_init = httpx2.AsyncHTTPTransport.__init__

    def recording_init(self: Any, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        self.recorded_proxy = kwargs.get("proxy")

    async def canned_send(self: Any, request: httpx2.Request) -> httpx2.Response:
        served_by_proxy.append(self.recorded_proxy)
        return httpx2.Response(200, content=b"{}", request=request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "__init__", recording_init)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", canned_send)

    await _CASES[case]()

    assert served_by_proxy == [None]
