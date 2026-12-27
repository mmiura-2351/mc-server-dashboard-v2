"""httpx2-backed :class:`JsonFetcher` (FR-VER-2).

A non-2xx response, a transport error or a fetch past :data:`DEADLINE_SECONDS` becomes a
:class:`FetchError` so the retry/cache wrapper can decide between a retry, a cached
fallback, or surfacing catalog-unavailable.

The body is **streamed** and capped at :data:`MAX_MANIFEST_BYTES` of decoded bytes, the
same pattern as :class:`HttpxJarFetcher`, so a runaway, hostile, or highly compressed
response is aborted mid-stream instead of buffered whole.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx2

from mc_server_dashboard_api import upstream_json
from mc_server_dashboard_api.versions.adapters.ssrf_guard import (
    BlockedHostError,
    assert_url_allowed,
)
from mc_server_dashboard_api.versions.domain.fetcher import (
    FetchError,
    FetchNotFoundError,
    JsonFetcher,
)

# Bounds each connect, read and write, so a source that goes silent fails the fetch.
_TIMEOUT = httpx2.Timeout(10.0)

# The whole fetch. The timeouts above start again with each byte, so they never end one
# that a source keeps sending slowly.
DEADLINE_SECONDS = 30.0

# Hard ceiling on a single manifest/catalog document, counted on decoded bytes.
# The largest document the catalogs fetch is Fabric's per-game loader list (~0.6 MB in
# late 2026). 10 MiB leaves over 15x headroom for growth and matches the Modrinth
# adapter's JSON cap.
MAX_MANIFEST_BYTES = 10 * 1024 * 1024


class HttpxJsonFetcher(JsonFetcher):
    """Fetch a document over HTTP with httpx2, mapping failures to FetchError.

    It keeps no copies, so it has no use for ``validate``.
    """

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        try:
            pinned = await assert_url_allowed(url)
            async with (
                asyncio.timeout(DEADLINE_SECONDS),
                httpx2.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client,
            ):
                async with client.stream(
                    "GET",
                    pinned.url,
                    headers=pinned.headers,
                    extensions=pinned.extensions,
                ) as response:
                    _check_not_found(response)
                    response.raise_for_status()
                    return upstream_json.loads(await _read_capped(response))
        except BlockedHostError as exc:
            raise FetchError(str(exc)) from exc
        except (httpx2.HTTPError, ValueError) as exc:
            raise FetchError(str(exc)) from exc
        except TimeoutError as exc:
            raise _past_deadline() from exc

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        try:
            pinned = await assert_url_allowed(url)
            async with (
                asyncio.timeout(DEADLINE_SECONDS),
                httpx2.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client,
            ):
                async with client.stream(
                    "GET",
                    pinned.url,
                    headers=pinned.headers,
                    extensions=pinned.extensions,
                ) as response:
                    _check_not_found(response)
                    response.raise_for_status()
                    # Every text document read here is UTF-8. The charset the answer
                    # declares is not used: it can name a codec that decodes no text.
                    body = await _read_capped(response)
                    return body.decode("utf-8", errors="replace")
        except BlockedHostError as exc:
            raise FetchError(str(exc)) from exc
        except httpx2.HTTPError as exc:
            raise FetchError(str(exc)) from exc
        except TimeoutError as exc:
            raise _past_deadline() from exc


def _past_deadline() -> FetchError:
    return FetchError(f"document not received within {DEADLINE_SECONDS:g} s")


def _check_not_found(response: httpx2.Response) -> None:
    """Raise :class:`FetchNotFoundError` if the response is 404."""

    if response.status_code == 404:
        raise FetchNotFoundError(f"404 Not Found: {response.url}")


async def _read_capped(response: httpx2.Response) -> bytes:
    """Buffer the streamed (decoded) body, aborting the moment it crosses the cap."""

    chunks = bytearray()
    async for chunk in response.aiter_bytes():
        chunks += chunk
        if len(chunks) > MAX_MANIFEST_BYTES:
            raise FetchError(
                f"document exceeded {MAX_MANIFEST_BYTES} bytes; aborted: {response.url}"
            )
    return bytes(chunks)
