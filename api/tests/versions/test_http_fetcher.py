"""HTTP JSON/text fetcher: SSRF guard + typed transport errors (FR-VER-2).

The real :class:`HttpxJsonFetcher` is driven over an httpx2 ``MockTransport`` (no
live network). Verifies the happy paths pass the SSRF guard and return the
document, and that the guard refuses a URL resolving to a private IP or a
non-HTTPS URL — surfaced as :class:`FetchError` for the retry/cache wrapper.
"""

from __future__ import annotations

import asyncio
import functools
import gzip
import json
from collections.abc import AsyncIterator

import httpx2
import pytest

from mc_server_dashboard_api.versions.adapters import http_fetcher, ssrf_guard
from mc_server_dashboard_api.versions.adapters.http_fetcher import HttpxJsonFetcher
from mc_server_dashboard_api.versions.adapters.retry_cache import RetryCachingFetcher
from mc_server_dashboard_api.versions.adapters.vanilla import (
    _MANIFEST_URL,
    VanillaCatalog,
)
from mc_server_dashboard_api.versions.domain.errors import CatalogUnavailableError
from mc_server_dashboard_api.versions.domain.fetcher import (
    FetchError,
    FetchNotFoundError,
)
from mc_server_dashboard_api.versions.domain.value_objects import ServerType

_URL = "https://example.test/manifest.json"


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler: object) -> None:
    """Route the adapter's httpx2 client through a MockTransport and stub DNS.

    The SSRF guard's resolver is stubbed to a public IP so it is a pass-through
    for the mocked host (the tests never touch real DNS).
    """

    transport = httpx2.MockTransport(handler)  # type: ignore[arg-type]
    patched = functools.partial(httpx2.AsyncClient, transport=transport)
    monkeypatch.setattr(httpx2, "AsyncClient", patched)

    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)


@pytest.mark.asyncio
async def test_get_json_returns_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"latest": "1.21.1"})

    _install_transport(monkeypatch, handler)
    assert await HttpxJsonFetcher().get_json(_URL) == {"latest": "1.21.1"}


@pytest.mark.asyncio
async def test_get_text_returns_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="<metadata/>")

    _install_transport(monkeypatch, handler)
    assert await HttpxJsonFetcher().get_text(_URL) == "<metadata/>"


@pytest.mark.asyncio
@pytest.mark.parametrize("charset", ["hex", "undefined"])
async def test_get_text_ignores_a_charset_that_decodes_no_text(
    monkeypatch: pytest.MonkeyPatch, charset: str
) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"Content-Type": f"text/xml; charset={charset}"},
            content=b"<metadata/>",
        )

    _install_transport(monkeypatch, handler)
    assert await HttpxJsonFetcher().get_text(_URL) == "<metadata/>"


@pytest.mark.asyncio
async def test_get_json_non_2xx_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, content=b"upstream down")

    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchError):
        await HttpxJsonFetcher().get_json(_URL)


@pytest.mark.asyncio
async def test_get_json_private_ip_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A URL resolving to a private IP is refused before any request."""

    async def _private_resolver(_host: str) -> list[str]:
        return ["169.254.169.254"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _private_resolver)
    with pytest.raises(FetchError, match="private"):
        await HttpxJsonFetcher().get_json(_URL)


@pytest.mark.asyncio
async def test_get_text_private_ip_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _private_resolver(_host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _private_resolver)
    with pytest.raises(FetchError, match="private"):
        await HttpxJsonFetcher().get_text(_URL)


@pytest.mark.asyncio
async def test_get_json_404_is_fetch_not_found_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 404 is a definitive 'not found', distinct from a transient error."""

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, content=b"not found")

    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchNotFoundError):
        await HttpxJsonFetcher().get_json(_URL)


@pytest.mark.asyncio
async def test_get_text_404_is_fetch_not_found_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, content=b"not found")

    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchNotFoundError):
        await HttpxJsonFetcher().get_text(_URL)


@pytest.mark.asyncio
async def test_get_json_non_https_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)
    with pytest.raises(FetchError, match="HTTPS"):
        await HttpxJsonFetcher().get_json("http://example.test/manifest.json")


@pytest.mark.asyncio
async def test_get_json_does_not_follow_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 3xx redirect is surfaced, never transparently followed.

    Pins the SSRF no-redirect invariant independently of the httpx2 default: the
    redirect target must never be requested. A future httpx2 default flip or an
    accidental ``follow_redirects=True`` would issue a second request to the
    ``Location`` target through the same transport, which the handler would see.

    The request URL is the pinned-IP form (SSRF guard pins the resolved address
    into the URL), so the handler matches on that.
    """

    requested: list[str] = []
    redirect_target = "https://redirect-target.test/internal"
    pinned_url = "https://93.184.216.34/manifest.json"

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        if str(request.url) == pinned_url:
            return httpx2.Response(302, headers={"Location": redirect_target})
        return httpx2.Response(200, json={"followed": True})

    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchError):
        await HttpxJsonFetcher().get_json(_URL)
    assert requested == [pinned_url]


@pytest.mark.asyncio
async def test_get_json_connects_to_pinned_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The HTTP request goes to the resolver-stubbed IP, not the hostname.

    Anti-rebinding regression: the SSRF guard resolves DNS and pins the IP into
    the request URL. A second DNS lookup (which could return a different, internal
    address) must never happen.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "93.184.216.34"
        return httpx2.Response(200, json={"ok": True})

    _install_transport(monkeypatch, handler)
    await HttpxJsonFetcher().get_json(_URL)


@pytest.mark.asyncio
async def test_get_json_over_cap_body_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manifest larger than the cap is refused, not parsed."""

    monkeypatch.setattr(http_fetcher, "MAX_MANIFEST_BYTES", 8, raising=False)

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"padding": "well past eight bytes"})

    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchError, match="exceeded"):
        await HttpxJsonFetcher().get_json(_URL)


@pytest.mark.asyncio
async def test_get_text_over_cap_body_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(http_fetcher, "MAX_MANIFEST_BYTES", 8, raising=False)

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="<metadata>well past eight</metadata>")

    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchError, match="exceeded"):
        await HttpxJsonFetcher().get_text(_URL)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_json", "get_text"])
async def test_compressed_manifest_is_aborted_before_it_is_inflated_whole(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """The cap counts decoded bytes, so a small gzip body cannot slip past it.

    The body is valid JSON that inflates to 32x the cap: it must be refused while
    streaming, with only a bounded amount ever inflated.
    """

    cap = 1024 * 1024
    monkeypatch.setattr(http_fetcher, "MAX_MANIFEST_BYTES", cap, raising=False)
    bomb = gzip.compress(b'{"pad": "' + b"a" * (32 * cap) + b'"}')

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx2.ByteStream(bomb)
        )

    inflated = 0
    aiter_bytes = httpx2.Response.aiter_bytes

    async def counting(
        self: httpx2.Response, chunk_size: int | None = None
    ) -> AsyncIterator[bytes]:
        nonlocal inflated
        async for chunk in aiter_bytes(self, chunk_size):
            inflated += len(chunk)
            yield chunk

    monkeypatch.setattr(httpx2.Response, "aiter_bytes", counting)
    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchError, match="exceeded"):
        await getattr(HttpxJsonFetcher(), method)(_URL)
    assert inflated <= 4 * cap


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_json", "get_text"])
async def test_non_ascii_host_is_fetch_error(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A non-ASCII host is refused by the guard, not left to fail encoding."""

    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(200, json={})

    _install_transport(monkeypatch, handler)
    with pytest.raises(FetchError, match="ASCII"):
        await getattr(HttpxJsonFetcher(), method)("https://bücher.example/x.json")
    assert requested == []


@pytest.mark.asyncio
async def test_json_nested_past_the_parser_is_an_outage_that_keeps_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body ``json.loads`` raises ``RecursionError`` for is unreadable.

    The real stack answers it as it answers any other unreadable body: with no
    cached entry, the typed outage (503 ``catalog_unavailable`` at the edge);
    with one, the entry, which a background refresh of the body keeps.
    """

    manifest = {"versions": [{"id": "1.21.1", "type": "release"}]}
    good = json.dumps(manifest).encode()
    nested = b"[" * 200_000 + b"]" * 200_000
    body = {"content": nested}

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body["content"])

    _install_transport(monkeypatch, handler)
    fetcher = RetryCachingFetcher(inner=HttpxJsonFetcher())
    catalog = VanillaCatalog(fetcher=fetcher)
    with pytest.raises(CatalogUnavailableError):
        await catalog.list_versions(ServerType.VANILLA)

    body["content"] = good
    offered = await catalog.list_versions(ServerType.VANILLA)  # primes the entry
    body["content"] = nested
    # Served from the entry; the refresh it starts reads the nested body.
    assert await catalog.list_versions(ServerType.VANILLA) == offered
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    # A read that asks the source first falls back to the entry.
    assert await fetcher.get_json(_MANIFEST_URL) == manifest
    await fetcher.aclose()
