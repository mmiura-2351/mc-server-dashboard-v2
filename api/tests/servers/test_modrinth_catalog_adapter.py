"""Adapter-level tests for ModrinthCatalog security hardening (issue #1159).

Tests redirect validation, JSON response size cap, and the production adapter's
host-allowlist enforcement — these cannot be tested through the FakeCatalogProvider.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest

from mc_server_dashboard_api.servers.adapters.modrinth_catalog import (
    _ALLOWED_DOWNLOAD_HOSTS,
    _LOOKUP_BATCH,
    _MAX_JSON_BYTES,
    _MAX_REDIRECTS,
    _TEAM_OWNER_CACHE,
    ModrinthCatalog,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import CatalogFile
from mc_server_dashboard_api.servers.domain.errors import CatalogUpstreamFailedError

# -- SSRF redirect bypass --


async def test_download_redirect_to_disallowed_host_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redirect from an allowed host to an internal/disallowed host is blocked."""
    import mc_server_dashboard_api.versions.adapters.ssrf_guard as ssrf_guard

    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if "/data/test.jar" in str(request.url):
            return httpx2.Response(
                302,
                headers={"location": "https://169.254.169.254/metadata"},
            )
        return httpx2.Response(200, content=b"secret")

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog()
    original = catalog.download_file

    async def _patched_download(url: str) -> bytes:
        real_init = httpx2.AsyncClient.__init__

        def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            kwargs.pop("follow_redirects", None)
            real_init(self_client, **kwargs)

        httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
        try:
            return await original(url)
        finally:
            httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    with pytest.raises(CatalogUpstreamFailedError, match="disallowed host"):
        await _patched_download("https://cdn.modrinth.com/data/test.jar")


async def test_download_too_many_redirects_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More than _MAX_REDIRECTS hops raises CatalogUpstreamFailedError."""
    import mc_server_dashboard_api.versions.adapters.ssrf_guard as ssrf_guard

    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)

    call_count = 0

    def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal call_count
        call_count += 1
        # Always redirect back to an allowed host.
        return httpx2.Response(
            302,
            headers={
                "location": f"https://cdn.modrinth.com/data/test.jar?r={call_count}"
            },
        )

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog()
    original = catalog.download_file

    async def _patched_download(url: str) -> bytes:
        real_init = httpx2.AsyncClient.__init__

        def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            kwargs.pop("follow_redirects", None)
            real_init(self_client, **kwargs)

        httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
        try:
            return await original(url)
        finally:
            httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    with pytest.raises(CatalogUpstreamFailedError, match="too many redirects"):
        await _patched_download("https://cdn.modrinth.com/data/test.jar")

    # Verify we made exactly _MAX_REDIRECTS + 1 attempts (initial + redirects).
    assert call_count == _MAX_REDIRECTS


async def test_download_redirect_to_non_https_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redirect from HTTPS to HTTP is blocked."""
    import mc_server_dashboard_api.versions.adapters.ssrf_guard as ssrf_guard

    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            302,
            headers={"location": "http://cdn.modrinth.com/data/test.jar"},
        )

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog()
    original = catalog.download_file

    async def _patched_download(url: str) -> bytes:
        real_init = httpx2.AsyncClient.__init__

        def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            kwargs.pop("follow_redirects", None)
            real_init(self_client, **kwargs)

        httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
        try:
            return await original(url)
        finally:
            httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    with pytest.raises(CatalogUpstreamFailedError, match="non-HTTPS"):
        await _patched_download("https://cdn.modrinth.com/data/test.jar")


# -- DNS-rebinding / private-IP check (issue #1417, #2155) --


async def test_download_rejects_hostname_resolving_to_private_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """download_file rejects an allowed hostname that resolves to a private IP."""
    import mc_server_dashboard_api.versions.adapters.ssrf_guard as ssrf_guard

    async def _private_resolver(_host: str) -> list[str]:
        return ["10.0.0.1"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _private_resolver)
    catalog = ModrinthCatalog()

    with pytest.raises(CatalogUpstreamFailedError, match="private"):
        await catalog.download_file("https://cdn.modrinth.com/data/test.jar")


async def test_download_pins_resolved_ip_in_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """download_file connects to the resolved IP, not the hostname (anti-rebinding)."""
    import mc_server_dashboard_api.versions.adapters.ssrf_guard as ssrf_guard

    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)

    captured_requests: list[httpx2.Request] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured_requests.append(request)
        return httpx2.Response(200, content=b"jar-content")

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog()
    original = catalog.download_file

    async def _patched_download(url: str) -> bytes:
        real_init = httpx2.AsyncClient.__init__

        def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            real_init(self_client, **kwargs)

        httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
        try:
            return await original(url)
        finally:
            httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    await _patched_download("https://cdn.modrinth.com/data/test.jar")

    assert len(captured_requests) == 1
    req = captured_requests[0]
    # The request URL uses the resolved IP, not the hostname.
    assert "93.184.216.34" in str(req.url)
    assert "cdn.modrinth.com" not in str(req.url)
    # The Host header carries the original hostname for TLS/virtual-host routing.
    assert req.headers.get("host") == "cdn.modrinth.com"


# -- Unbounded JSON response --


async def test_get_json_oversized_response_raises() -> None:
    """A JSON response exceeding _MAX_JSON_BYTES raises CatalogUpstreamFailedError."""
    oversized = b"x" * (_MAX_JSON_BYTES + 1)

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=oversized)

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError, match="response too large"):
            await catalog.search(
                query="test", loader="fabric", game_versions=["1.20.4"]
            )
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]


async def test_get_json_enforces_limit_during_streaming() -> None:
    """Size limit is enforced during streaming, not after full buffering.

    A body 5x the limit should trigger CatalogUpstreamFailedError without the
    entire body being consumed by the application-level reader.
    """
    chunk_size = 64 * 1024
    total_body_size = _MAX_JSON_BYTES * 5
    chunks_yielded = 0

    class _TrackingStream(httpx2.AsyncByteStream):
        """Yields chunks and tracks how many were consumed."""

        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal chunks_yielded
            sent = 0
            while sent < total_body_size:
                size = min(chunk_size, total_body_size - sent)
                yield b"x" * size
                chunks_yielded += 1
                sent += size

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=_TrackingStream())

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError, match="response too large"):
            await catalog.search(
                query="test", loader="fabric", game_versions=["1.20.4"]
            )
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    # With streaming, we should stop well before consuming all chunks.
    # total chunks if fully consumed = total_body_size / chunk_size = ~800.
    # With streaming cutoff just past _MAX_JSON_BYTES, ~160 chunks at most.
    total_chunks = total_body_size // chunk_size
    assert chunks_yielded < total_chunks, (
        f"Expected early cutoff but consumed {chunks_yielded}/{total_chunks} chunks"
    )


# -- Constants sanity --


def test_max_redirects_is_positive() -> None:
    assert _MAX_REDIRECTS >= 1


def test_max_json_bytes_is_positive() -> None:
    assert _MAX_JSON_BYTES >= 1


def test_allowed_download_hosts_non_empty() -> None:
    assert len(_ALLOWED_DOWNLOAD_HOSTS) > 0


# -- URL path encoding (issue #1416) --


async def test_get_project_encodes_slug_in_url_path() -> None:
    """Slugs with special characters are percent-encoded in the URL path."""
    captured_urls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured_urls.append(str(request.url))
        return httpx2.Response(
            200,
            content=b'{"id":"abc","slug":"my mod","title":"My Mod"}',
        )

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        await catalog.get_project("my mod/v2")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    assert len(captured_urls) == 1
    # Space → %20, slash → %2F — must not appear unencoded in the path.
    assert "my%20mod%2Fv2" in captured_urls[0] or "my+mod" not in captured_urls[0]
    assert "/project/my mod/v2" not in captured_urls[0]
    assert "my%20mod%2Fv2" in captured_urls[0]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"<html><body>Service Unavailable</body></html>", id="html"),
        # ``json.loads`` raises RecursionError for it, not ValueError (#4740).
        pytest.param(b"[" * 200_000 + b"]" * 200_000, id="nested-past-the-parser"),
    ],
)
async def test_get_json_unreadable_body_raises_catalog_unavailable(
    body: bytes,
) -> None:
    """A 200 body it cannot read as JSON raises CatalogUpstreamFailedError."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body)

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError):
            await catalog.search(
                query="test", loader="fabric", game_versions=["1.20.4"]
            )
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]


async def test_search_shape_error_raises_catalog_unavailable() -> None:
    """A valid JSON response with unexpected shape raises CatalogUpstreamFailedError."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        # Return a JSON array instead of the expected object with "hits".
        return httpx2.Response(200, content=b'["unexpected", "array"]')

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError):
            await catalog.search(
                query="test", loader="fabric", game_versions=["1.20.4"]
            )
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]


async def test_get_project_shape_error_raises_catalog_unavailable() -> None:
    """get_project raises CatalogUpstreamFailedError when required keys are missing."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        # Return valid JSON but missing the required "id" key.
        return httpx2.Response(200, content=b'{"slug":"test","title":"Test"}')

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError):
            await catalog.get_project("test")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]


async def test_list_versions_shape_error_raises_catalog_unavailable() -> None:
    """list_versions raises CatalogUpstreamFailedError on bad shape."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        # Return a list with an entry missing the required "id" key.
        return httpx2.Response(200, content=b'[{"version_number":"1.0"}]')

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError):
            await catalog.list_versions("test")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]


async def test_get_project_author_is_none_not_team_id() -> None:
    """get_project must not expose the opaque team ID as author (issue #1999)."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=b'{"id":"abc","slug":"fabric-api","title":"Fabric API",'
            b'"team":"peSx5UYg","description":"","body":""}',
        )

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        project = await catalog.get_project("fabric-api")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    assert project.author is None


async def test_get_project_resolves_author_from_team_owner() -> None:
    """get_project resolves author to the team owner's username (issue #2163)."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if "/team/" in url and url.endswith("/members"):
            return httpx2.Response(
                200,
                content=b'[{"role":"Member","user":{"username":"helper"}},'
                b'{"role":"Owner","user":{"username":"jellysquid3"}}]',
            )
        return httpx2.Response(
            200,
            content=b'{"id":"abc","slug":"sodium","title":"Sodium",'
            b'"team":"team-resolve-1","description":"","body":""}',
        )

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")
    _TEAM_OWNER_CACHE.clear()

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        project = await catalog.get_project("sodium")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    assert project.author == "jellysquid3"


async def test_get_project_caches_team_owner_resolution() -> None:
    """The team owner is resolved once and reused across get_project calls.

    A fresh adapter instance per call still hits the cache (issue #2163): the
    members endpoint is queried only once for the same team.
    """
    members_calls = 0

    def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal members_calls
        url = str(request.url)
        if "/team/" in url and url.endswith("/members"):
            members_calls += 1
            return httpx2.Response(
                200,
                content=b'[{"role":"Owner","user":{"username":"owner-x"}}]',
            )
        return httpx2.Response(
            200,
            content=b'{"id":"abc","slug":"proj","title":"Proj",'
            b'"team":"team-cache-1","description":"","body":""}',
        )

    transport = httpx2.MockTransport(_handler)
    _TEAM_OWNER_CACHE.clear()

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        first = await ModrinthCatalog(
            base_url="https://api.modrinth.com/v2"
        ).get_project("proj")
        second = await ModrinthCatalog(
            base_url="https://api.modrinth.com/v2"
        ).get_project("proj")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    assert first.author == "owner-x"
    assert second.author == "owner-x"
    assert members_calls == 1


async def test_get_project_non_dict_json_raises_catalog_unavailable() -> None:
    """A top-level project response that is not a JSON object is wrapped.

    Author resolution reads ``data.get("team")``; a list body would raise a
    raw AttributeError unless the lookup is guarded (issue #2163).
    """

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b'["unexpected", "array"]')

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError):
            await catalog.get_project("test")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]


async def test_get_project_non_string_team_raises_catalog_unavailable() -> None:
    """A non-string ``team`` field is wrapped rather than escaping (issue #2163).

    ``quote()`` on a non-string raises TypeError inside author resolution; it
    must surface as CatalogUpstreamFailedError like any other bad-shape response.
    """

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=b'{"id":"abc","slug":"x","title":"X","team":123,'
            b'"description":"","body":""}',
        )

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        with pytest.raises(CatalogUpstreamFailedError):
            await catalog.get_project("x")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]


async def test_list_versions_encodes_slug_in_url_path() -> None:
    """list_versions also percent-encodes the slug in the URL path."""
    captured_urls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured_urls.append(str(request.url))
        return httpx2.Response(200, content=b"[]")

    transport = httpx2.MockTransport(_handler)
    catalog = ModrinthCatalog(base_url="https://api.modrinth.com/v2")

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        real_init(self_client, **kwargs)

    httpx2.AsyncClient.__init__ = patched_init  # type: ignore[assignment]
    try:
        await catalog.list_versions("slug/with/slashes")
    finally:
        httpx2.AsyncClient.__init__ = real_init  # type: ignore[method-assign]

    assert len(captured_urls) == 1
    assert "slug%2Fwith%2Fslashes" in captured_urls[0]


# -- Bulk lookups (issue #4987) --

_ESSX_CHAT_SHA512 = (
    "ca64e1c7833fc01a91241ad4bab8213252047469dd01d330606b2198d5d9a6a0"
    "83cc2c00489c42c3e4ff14472ec9a45a5a8d9e84d7240e9eb18d3fe10af3e3c4"
)
_SODIUM_SHA512 = (
    "76c151defafcee9aedcdfaee142bc9ca426bd2b2cccd15994e10c5a4ed8d7e0c"
    "3e2b38466cd3b4810d125908a091576f6e5e9908be016dc62fb6c23843e4f8a0"
)
_UNKNOWN_SHA512 = "0" * 128

# Modrinth's answer to ``POST /v2/version_files`` for the three hashes above,
# recorded on 2026-12-14 and trimmed: the EssentialsX version lists three of
# its nine files, and long lists and free text are cut. The unknown hash is
# absent, as Modrinth answered. EssentialsXChat is not its version's primary
# file, so the test tells the matching file from the primary one.
_VERSION_FILES_ANSWER: dict[str, Any] = {
    _ESSX_CHAT_SHA512: {
        "id": "puUfqBpY",
        "project_id": "hXiIvTyT",
        "version_number": "2.20.1",
        "name": "2.20.1 - The Trails and Tales Update",
        "version_type": "release",
        "status": "listed",
        "changelog": "## Highlights",
        "game_versions": ["1.20.1", "1.8.8", "1.9.4"],
        "loaders": ["bukkit", "paper", "spigot"],
        "date_published": "2023-08-05T20:14:51.163791Z",
        "dependencies": [],
        "files": [
            {
                "hashes": {
                    "sha1": "e626f9f250470bcf2feffbc3740f738f9cee50ef",
                    "sha512": (
                        "d6453063b8197b96c5f244f5b23bd97abf75c9bd60206e1f9e40ae4bb6e93d01"
                        "41a3b253dce588a6335a43f8c2c37f02d14563587668edbff0d60daac80b42ca"
                    ),
                },
                "url": "https://cdn.modrinth.com/data/hXiIvTyT/versions/puUfqBpY/EssentialsX-2.20.1.jar",
                "filename": "EssentialsX-2.20.1.jar",
                "primary": True,
                "size": 3070345,
                "file_type": None,
            },
            {
                "hashes": {
                    "sha1": "cf5c055984b808512b2f5c23dd7c7de8806f072f",
                    "sha512": _ESSX_CHAT_SHA512,
                },
                "url": "https://cdn.modrinth.com/data/hXiIvTyT/versions/puUfqBpY/EssentialsXChat-2.20.1.jar",
                "filename": "EssentialsXChat-2.20.1.jar",
                "primary": False,
                "size": 17829,
                "file_type": None,
            },
            {
                "hashes": {
                    "sha1": "68dfe0e04217ecf27bb255d4a6b993ddd6c7830d",
                    "sha512": (
                        "ad12d4b00189a077da9b6b95d0e3f565cf9fba4e5404a2011beccb187816d749"
                        "093d868b14134f8682082847273d732ae869852f28100b90a8cc21175afef674"
                    ),
                },
                "url": "https://cdn.modrinth.com/data/hXiIvTyT/versions/puUfqBpY/EssentialsXSpawn-2.20.1.jar",
                "filename": "EssentialsXSpawn-2.20.1.jar",
                "primary": False,
                "size": 18122,
                "file_type": None,
            },
        ],
    },
    _SODIUM_SHA512: {
        "id": "P6SEPTir",
        "project_id": "AANobbMI",
        "version_number": "mc1.21.1-0.8.15-fabric",
        "name": "Sodium 0.8.15 for Fabric 1.21.1",
        "version_type": "release",
        "status": "listed",
        "changelog": "",
        "game_versions": ["1.21.1"],
        "loaders": ["fabric"],
        "date_published": "2026-12-08T16:07:21.236082Z",
        "dependencies": [],
        "files": [
            {
                "hashes": {
                    "sha1": "b3010f80fdc0d2b152bdf8185a614b55a910a455",
                    "sha512": _SODIUM_SHA512,
                },
                "url": "https://cdn.modrinth.com/data/AANobbMI/versions/P6SEPTir/sodium-fabric-0.8.15%2Bmc1.21.1.jar",
                "filename": "sodium-fabric-0.8.15+mc1.21.1.jar",
                "primary": True,
                "size": 1578370,
                "file_type": None,
            }
        ],
    },
}

# Modrinth's answer to ``GET /v2/projects`` for ``P7dR8mSH``, ``AANobbMI`` and
# the unknown ``zzzzzzzz``, recorded on 2026-12-14 and trimmed: long lists and
# free text are cut. The unknown id is absent, as Modrinth answered.
_PROJECTS_ANSWER: list[dict[str, Any]] = [
    {
        "id": "P7dR8mSH",
        "slug": "fabric-api",
        "project_type": "mod",
        "team": "BZoBsPo6",
        "title": "Fabric API",
        "description": (
            "Lightweight and modular API providing common hooks and "
            "intercompatibility measures utilized by mods using the Fabric "
            "toolchain."
        ),
        "body": "# Fabric API\n\nEssential hooks for modding with Fabric.",
        "client_side": "optional",
        "server_side": "optional",
        "downloads": 301498208,
        "icon_url": "https://cdn.modrinth.com/data/P7dR8mSH/icon.png",
        "categories": ["library"],
        "loaders": ["fabric"],
        "game_versions": ["26.4.1-rc-1", "26w14a"],
        "versions": ["7GNp109z", "KQPTsS3l"],
    },
    {
        "id": "AANobbMI",
        "slug": "sodium",
        "project_type": "mod",
        "team": "4reLOAKe",
        "title": "Sodium",
        "description": (
            "A high-performance rendering engine replacement for Minecraft, "
            "which greatly improves frame rates and reduces micro-stutter."
        ),
        "body": "**This mod is the result of thousands of hours of development",
        "client_side": "required",
        "server_side": "unsupported",
        "downloads": 264688133,
        "icon_url": "https://cdn.modrinth.com/data/AANobbMI/295862f4724dc3f78df3447ad6072b2dcd3ef0c9_96.webp",
        "categories": ["optimization"],
        "loaders": ["fabric", "neoforge", "quilt"],
        "game_versions": ["26.4", "26.4-rc-2"],
        "versions": ["dlZOrj9H", "Q5eO2uNw"],
    },
]


def _route_to(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> None:
    """Send every request the adapter makes to ``handler``."""
    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = httpx2.MockTransport(handler)
        real_init(self_client, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", patched_init)


async def test_versions_by_sha512_maps_each_known_hash_to_its_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each known hash maps to its project id, its version and the file with
    that hash, which need not be the version's primary file. An unknown hash is
    left out."""
    requests: list[httpx2.Request] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json=_VERSION_FILES_ANSWER)

    _route_to(monkeypatch, _handler)
    asked = [_ESSX_CHAT_SHA512, _SODIUM_SHA512, _UNKNOWN_SHA512]

    found = await ModrinthCatalog().versions_by_sha512(asked)

    assert [(r.method, r.url.path) for r in requests] == [("POST", "/v2/version_files")]
    assert json.loads(requests[0].content) == {"hashes": asked, "algorithm": "sha512"}
    assert set(found) == {_ESSX_CHAT_SHA512, _SODIUM_SHA512}
    chat = found[_ESSX_CHAT_SHA512]
    assert chat.project_id == "hXiIvTyT"
    assert chat.version.version_id == "puUfqBpY"
    assert chat.version.version_number == "2.20.1"
    assert len(chat.version.files) == 3
    assert chat.file == CatalogFile(
        url="https://cdn.modrinth.com/data/hXiIvTyT/versions/puUfqBpY/EssentialsXChat-2.20.1.jar",
        filename="EssentialsXChat-2.20.1.jar",
        size=17829,
        sha512=_ESSX_CHAT_SHA512,
        primary=False,
        sha1="cf5c055984b808512b2f5c23dd7c7de8806f072f",
    )
    sodium = found[_SODIUM_SHA512]
    assert sodium.project_id == "AANobbMI"
    assert sodium.version.version_id == "P6SEPTir"
    assert sodium.file.filename == "sodium-fabric-0.8.15+mc1.21.1.jar"
    assert sodium.file.sha1 == "b3010f80fdc0d2b152bdf8185a614b55a910a455"


async def test_get_projects_returns_each_project_with_its_title_and_sides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each known project is returned under its id with its title and its two
    sides. An unknown id is left out, and no author lookup is made."""
    requests: list[httpx2.Request] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json=_PROJECTS_ANSWER)

    _route_to(monkeypatch, _handler)
    asked = ["P7dR8mSH", "AANobbMI", "zzzzzzzz"]

    found = await ModrinthCatalog().get_projects(asked)

    assert [(r.method, r.url.path) for r in requests] == [("GET", "/v2/projects")]
    assert json.loads(requests[0].url.params["ids"]) == asked
    assert {
        project_id: (p.title, p.client_side, p.server_side, p.author)
        for project_id, p in found.items()
    } == {
        "P7dR8mSH": ("Fabric API", "optional", "optional", None),
        "AANobbMI": ("Sodium", "required", "unsupported", None),
    }


async def test_bulk_lookups_send_a_long_list_in_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list longer than one batch is sent as several requests and answered
    as one result."""
    batches: dict[str, list[list[str]]] = {"hashes": [], "ids": []}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            hashes = json.loads(request.content)["hashes"]
            batches["hashes"].append(hashes)
            return httpx2.Response(
                200,
                json={
                    h: {
                        "id": f"v-{h[-8:]}",
                        "project_id": f"p-{h[-8:]}",
                        "files": [{"hashes": {"sha512": h}}],
                    }
                    for h in hashes
                },
            )
        ids = json.loads(request.url.params["ids"])
        batches["ids"].append(ids)
        return httpx2.Response(200, json=[{"id": i} for i in ids])

    _route_to(monkeypatch, _handler)
    hashes = [f"{i:0128x}" for i in range(_LOOKUP_BATCH + 1)]
    ids = [f"id{i:06d}" for i in range(_LOOKUP_BATCH + 1)]
    catalog = ModrinthCatalog()

    by_hash = await catalog.versions_by_sha512(hashes)
    projects = await catalog.get_projects(ids)

    assert batches == {
        "hashes": [hashes[:_LOOKUP_BATCH], hashes[_LOOKUP_BATCH:]],
        "ids": [ids[:_LOOKUP_BATCH], ids[_LOOKUP_BATCH:]],
    }
    assert sorted(by_hash) == hashes
    assert sorted(projects) == ids


@pytest.mark.parametrize("lookup", ["versions_by_sha512", "get_projects"])
async def test_a_bulk_lookup_answered_404_is_an_upstream_failure(
    monkeypatch: pytest.MonkeyPatch, lookup: str
) -> None:
    """An unknown hash or id is left out of a 200 answer, so a 404 means the
    endpoint itself failed (issue #4987), not that a project is missing."""

    _route_to(monkeypatch, lambda request: httpx2.Response(404))

    with pytest.raises(CatalogUpstreamFailedError):
        await getattr(ModrinthCatalog(), lookup)(["a" * 128])
