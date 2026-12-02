"""httpx2-backed :class:`JsonFetcher` (FR-VER-2).

The single module touching httpx2 at the transport edge (the grpcio/aioboto3
precedent: the network library is confined to one adapter). A non-2xx response or
a transport error becomes a :class:`FetchError` so the retry/cache wrapper can
decide between a retry, a cached fallback, or surfacing catalog-unavailable.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx2

from mc_server_dashboard_api.versions.adapters.ssrf_guard import (
    BlockedHostError,
    assert_url_allowed,
)
from mc_server_dashboard_api.versions.domain.fetcher import (
    FetchError,
    FetchNotFoundError,
    JsonFetcher,
)

# A bounded per-request timeout so a hung source cannot stall a request thread.
_TIMEOUT = httpx2.Timeout(10.0)


class HttpxJsonFetcher(JsonFetcher):
    """Fetch a document over HTTP with httpx2, mapping failures to FetchError.

    It keeps no copies, so it has no use for ``validate``.
    """

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        try:
            pinned = await assert_url_allowed(url)
            async with httpx2.AsyncClient(timeout=_TIMEOUT) as client:
                response = await client.get(
                    pinned.url,
                    headers=pinned.headers,
                    extensions=pinned.extensions,
                )
                _check_not_found(response)
                response.raise_for_status()
                return response.json()
        except BlockedHostError as exc:
            raise FetchError(str(exc)) from exc
        except (httpx2.HTTPError, ValueError) as exc:
            raise FetchError(str(exc)) from exc

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        try:
            pinned = await assert_url_allowed(url)
            async with httpx2.AsyncClient(timeout=_TIMEOUT) as client:
                response = await client.get(
                    pinned.url,
                    headers=pinned.headers,
                    extensions=pinned.extensions,
                )
                _check_not_found(response)
                response.raise_for_status()
                return response.text
        except BlockedHostError as exc:
            raise FetchError(str(exc)) from exc
        except httpx2.HTTPError as exc:
            raise FetchError(str(exc)) from exc


def _check_not_found(response: httpx2.Response) -> None:
    """Raise :class:`FetchNotFoundError` if the response is 404."""

    if response.status_code == 404:
        raise FetchNotFoundError(f"404 Not Found: {response.url}")
