"""The catalog adapters send the project URL as their contact (issue #5132).

Each case drives one request path of an adapter and records the ``User-Agent``
the transport receives. No socket is opened; the transport's send is replaced
by a canned response.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest

from mc_server_dashboard_api.servers.adapters.geysermc_catalog import GeyserMcCatalog
from mc_server_dashboard_api.servers.adapters.modrinth_catalog import ModrinthCatalog
from mc_server_dashboard_api.versions.adapters import ssrf_guard

_PROJECT_USER_AGENT = (
    "mc-server-dashboard/2.0 (+https://github.com/mmiura-2351/mc-server-dashboard-v2)"
)

_CASES: dict[str, Callable[[], Awaitable[object]]] = {
    "modrinth-metadata": lambda: ModrinthCatalog()._get_json("/project/x"),
    "modrinth-download": lambda: ModrinthCatalog().download_file(
        "https://cdn.modrinth.com/data/x.jar"
    ),
    "geysermc-metadata": lambda: GeyserMcCatalog()._get_json("/projects/x"),
    "geysermc-download": lambda: GeyserMcCatalog().download_file(
        "https://download.geysermc.org/x.jar"
    ),
}


@pytest.mark.parametrize("case", list(_CASES))
async def test_catalog_request_sends_the_project_user_agent(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)

    sent: list[str | None] = []

    async def canned_send(self: Any, request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers.get("user-agent"))
        return httpx2.Response(200, content=b"{}", request=request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", canned_send)

    await _CASES[case]()

    assert sent == [_PROJECT_USER_AGENT]
