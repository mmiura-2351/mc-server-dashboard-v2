"""Every outbound fetch ends at a total deadline.

The HTTP client's timeouts start again with each byte, so they never end a fetch whose
source keeps sending slowly. Each adapter is driven against a source that never
stops, over a mock transport.
"""

from __future__ import annotations

import asyncio
import functools
import io
from collections.abc import AsyncIterator, Awaitable, Callable
from types import ModuleType

import httpx2
import pytest

from mc_server_dashboard_api.servers.adapters import (
    geysermc_catalog,
    modrinth_catalog,
    mojang_player_directory,
)
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogUpstreamFailedError,
    PlayerLookupFailedError,
)
from mc_server_dashboard_api.versions.adapters import (
    http_fetcher,
    http_jar_fetcher,
    ssrf_guard,
)
from mc_server_dashboard_api.versions.domain.errors import JarDownloadError
from mc_server_dashboard_api.versions.domain.fetcher import FetchError

_MODRINTH_FILE = "https://cdn.modrinth.com/data/f.jar"
_GEYSERMC_FILE = "https://download.geysermc.org/v2/f.jar"


class _Drip(httpx2.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            yield b" "
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("module", "deadline", "fetch", "failure"),
    [
        (
            http_fetcher,
            "DEADLINE_SECONDS",
            lambda: http_fetcher.HttpxJsonFetcher().get_json("https://a.test/x"),
            FetchError,
        ),
        (
            http_fetcher,
            "DEADLINE_SECONDS",
            lambda: http_fetcher.HttpxJsonFetcher().get_text("https://a.test/x"),
            FetchError,
        ),
        (
            http_jar_fetcher,
            "DEADLINE_SECONDS",
            lambda: http_jar_fetcher.HttpxJarFetcher().fetch("https://a.test/x"),
            JarDownloadError,
        ),
        (
            modrinth_catalog,
            "_METADATA_DEADLINE_SECONDS",
            lambda: modrinth_catalog.ModrinthCatalog().list_versions("x"),
            CatalogUpstreamFailedError,
        ),
        (
            modrinth_catalog,
            "_DOWNLOAD_DEADLINE_SECONDS",
            lambda: modrinth_catalog.ModrinthCatalog().download_file_to(
                _MODRINTH_FILE, io.BytesIO(), max_bytes=1024 * 1024
            ),
            CatalogUpstreamFailedError,
        ),
        (
            geysermc_catalog,
            "_METADATA_DEADLINE_SECONDS",
            lambda: geysermc_catalog.GeyserMcCatalog().list_versions(
                "geysermc-floodgate", loader="paper"
            ),
            CatalogUpstreamFailedError,
        ),
        (
            geysermc_catalog,
            "_DOWNLOAD_DEADLINE_SECONDS",
            lambda: geysermc_catalog.GeyserMcCatalog().download_file(_GEYSERMC_FILE),
            CatalogUpstreamFailedError,
        ),
        (
            mojang_player_directory,
            "_DEADLINE_SECONDS",
            lambda: mojang_player_directory.MojangPlayerDirectory().find_java_player(
                "Notch"
            ),
            PlayerLookupFailedError,
        ),
    ],
)
async def test_a_fetch_that_keeps_delivering_slowly_ends_at_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    deadline: str,
    fetch: Callable[[], Awaitable[object]],
    failure: type[Exception],
) -> None:
    async def public(_host: str) -> list[str]:
        return ["93.184.216.34"]

    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, stream=_Drip()))
    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", public)
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        functools.partial(httpx2.AsyncClient, transport=transport),
    )
    monkeypatch.setattr(module, deadline, 0.1)

    async with asyncio.timeout(5):
        with pytest.raises(failure, match="within 0.1 s"):
            await fetch()
