"""httpx2-backed :class:`JarFetcher` (FR-VER-3).

The body is **streamed** (``aiter_bytes``) rather than read whole via
``response.content``, so a runaway or hostile response is aborted the moment it crosses
:data:`MAX_JAR_BYTES` instead of being buffered whole. The ensure-on-start use case
hashes the returned bytes against the source's published digest, when there is one,
before it stores them.

A non-2xx response, a transport error or a download past :data:`DEADLINE_SECONDS`
becomes :class:`JarDownloadError`, and an over-cap body becomes
:class:`JarTooLargeError`. The start then reuses the server's pooled JAR if it has one,
and otherwise fails before placement with a 503 ``jar_unavailable``.
"""

from __future__ import annotations

import asyncio

import httpx2

from mc_server_dashboard_api.versions.adapters.ssrf_guard import (
    BlockedHostError,
    assert_url_allowed,
)
from mc_server_dashboard_api.versions.domain.errors import (
    JarDownloadError,
    JarTooLargeError,
)
from mc_server_dashboard_api.versions.domain.jar_fetcher import JarFetcher

# JAR downloads are larger than manifest JSON, so the timeouts are longer.
_TIMEOUT = httpx2.Timeout(60.0)

# The whole download. The timeouts above start again with each byte, so they never end
# one that a source keeps sending slowly.
DEADLINE_SECONDS = 600.0

# Hard ceiling on a single JAR download. 512 MiB is generous for any Minecraft
# server JAR (vanilla/Paper server JARs are tens of MB) while bounding the memory a
# single download can consume before its hash is verified. A body that crosses this
# is aborted mid-stream.
MAX_JAR_BYTES = 512 * 1024 * 1024


class HttpxJarFetcher(JarFetcher):
    """Stream a JAR's bytes over HTTP with httpx2, capped at :data:`MAX_JAR_BYTES`."""

    async def fetch(self, url: str) -> bytes:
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
                    response.raise_for_status()
                    return await _read_capped(response)
        except BlockedHostError as exc:
            raise JarDownloadError(str(exc)) from exc
        except httpx2.HTTPError as exc:
            raise JarDownloadError(str(exc)) from exc
        except TimeoutError as exc:
            raise JarDownloadError(
                f"download not finished within {DEADLINE_SECONDS:g} s"
            ) from exc


async def _read_capped(response: httpx2.Response) -> bytes:
    """Buffer the streamed body, aborting the moment it crosses the cap."""

    chunks = bytearray()
    async for chunk in response.aiter_bytes():
        chunks += chunk
        if len(chunks) > MAX_JAR_BYTES:
            raise JarTooLargeError(
                f"JAR download exceeded {MAX_JAR_BYTES} bytes; aborted"
            )
    return bytes(chunks)
