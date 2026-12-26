"""SSRF guard for outbound catalog fetches: HTTPS-only + private-IP refusal.

A public address passes, private/loopback/link-local/CGNAT/IPv6-loopback are refused, a
non-HTTPS URL is refused, and DNS failure surfaces as a blocked host. The resolver is
injected so the tests never touch the network.

The returned :class:`PinnedRequest` pins the resolved IP into the request URL so callers
connect to the validated address, closing the DNS-rebinding TOCTOU window.
"""

from __future__ import annotations

import socket
from collections.abc import Callable

import pytest

from mc_server_dashboard_api.versions.adapters.ssrf_guard import (
    BlockedHostError,
    assert_url_allowed,
)

_PUBLIC = "https://example.com/server.jar"


def _resolver_for(*addrs: str) -> Callable[[str], list[str]]:
    """Return a resolver callback that yields the given addresses."""

    def _resolve(_: str) -> list[str]:
        return list(addrs)

    return _resolve


async def test_allows_public_host() -> None:
    """An HTTPS URL whose host resolves to a public IP returns a PinnedRequest."""
    result = await assert_url_allowed(_PUBLIC, _resolver=_resolver_for("93.184.216.34"))
    assert result.url == "https://93.184.216.34/server.jar"
    assert result.headers == {"Host": "example.com"}
    assert result.extensions == {"sni_hostname": "example.com"}


async def test_rejects_loopback() -> None:
    with pytest.raises(BlockedHostError, match="private"):
        await assert_url_allowed(_PUBLIC, _resolver=_resolver_for("127.0.0.1"))


async def test_rejects_rfc1918() -> None:
    with pytest.raises(BlockedHostError, match="private"):
        await assert_url_allowed(_PUBLIC, _resolver=_resolver_for("192.168.1.1"))


async def test_rejects_link_local() -> None:
    with pytest.raises(BlockedHostError, match="private"):
        await assert_url_allowed(_PUBLIC, _resolver=_resolver_for("169.254.169.254"))


async def test_rejects_ipv6_loopback() -> None:
    with pytest.raises(BlockedHostError, match="private"):
        await assert_url_allowed(_PUBLIC, _resolver=_resolver_for("::1"))


async def test_rejects_cgnat() -> None:
    with pytest.raises(BlockedHostError, match="private"):
        await assert_url_allowed(_PUBLIC, _resolver=_resolver_for("100.64.0.1"))


async def test_rejects_if_any_addr_private() -> None:
    """If any resolved address is private, the check fails."""
    with pytest.raises(BlockedHostError, match="private"):
        await assert_url_allowed(
            _PUBLIC, _resolver=_resolver_for("93.184.216.34", "10.0.0.1")
        )


async def test_rejects_non_https() -> None:
    with pytest.raises(BlockedHostError, match="HTTPS"):
        await assert_url_allowed(
            "http://example.com/server.jar", _resolver=_resolver_for("93.184.216.34")
        )


async def test_rejects_dns_failure() -> None:
    def _boom(_: str) -> list[str]:
        raise socket.gaierror("no such host")

    with pytest.raises(BlockedHostError, match="DNS resolution failed"):
        await assert_url_allowed(_PUBLIC, _resolver=_boom)


async def test_rejects_empty_resolver_result() -> None:
    """An empty resolver result must fail closed, not silently pass."""
    with pytest.raises(BlockedHostError, match="returned no addresses"):
        await assert_url_allowed(_PUBLIC, _resolver=_resolver_for())


async def test_rejects_url_without_host() -> None:
    """An HTTPS URL with no hostname is refused."""
    with pytest.raises(BlockedHostError, match="no host"):
        await assert_url_allowed(
            "https:///server.jar", _resolver=_resolver_for("93.184.216.34")
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:99999/server.jar",
        "https://[example.com/server.jar",
        # urlparse takes this one, and the HTTP client refuses it.
        "https://example.com/server\x01.jar",
    ],
)
async def test_rejects_malformed_url(url: str) -> None:
    with pytest.raises(BlockedHostError, match="malformed URL"):
        await assert_url_allowed(url, _resolver=_resolver_for("93.184.216.34"))


async def test_rejects_non_ascii_host() -> None:
    """A non-ASCII (IDNA U-label) host is refused before resolution.

    The pinned request carries the hostname in ``Host`` and SNI, which must be
    ASCII; the guard accepts only the A-label (``xn--``) form.
    """
    with pytest.raises(BlockedHostError, match="ASCII"):
        await assert_url_allowed(
            "https://bücher.example/server.jar",
            _resolver=_resolver_for("93.184.216.34"),
        )


async def test_rejects_host_the_idna_codec_refuses() -> None:
    """An ASCII host no resolver can encode (a 64-char label) is refused."""
    with pytest.raises(BlockedHostError, match="invalid host"):
        await assert_url_allowed(
            f"https://{'a' * 64}.example/server.jar",
            _resolver=_resolver_for("93.184.216.34"),
        )


async def test_rejects_host_with_a_control_character() -> None:
    """The resolver would read the name up to the NUL and check another host."""
    with pytest.raises(BlockedHostError, match="invalid host"):
        await assert_url_allowed(
            "https://example.com\x00.x/server.jar",
            _resolver=_resolver_for("93.184.216.34"),
        )


async def test_allows_a_label_host() -> None:
    """The ASCII A-label form of an internationalised host is accepted as-is."""
    result = await assert_url_allowed(
        "https://xn--bcher-kva.example/server.jar",
        _resolver=_resolver_for("93.184.216.34"),
    )
    assert result.headers == {"Host": "xn--bcher-kva.example"}


async def test_pinned_request_ipv6_brackets() -> None:
    """An IPv6-only result is bracketed in the pinned URL."""
    result = await assert_url_allowed(
        _PUBLIC, _resolver=_resolver_for("2606:2800:21f:cb07:6820:80da:af6b:8b2c")
    )
    assert result.url == "https://[2606:2800:21f:cb07:6820:80da:af6b:8b2c]/server.jar"
    assert result.headers == {"Host": "example.com"}
    assert result.extensions == {"sni_hostname": "example.com"}


async def test_pinned_request_preserves_port() -> None:
    """An explicit port in the URL is preserved in the pinned URL."""
    result = await assert_url_allowed(
        "https://example.com:8443/server.jar",
        _resolver=_resolver_for("93.184.216.34"),
    )
    assert result.url == "https://93.184.216.34:8443/server.jar"


async def test_pinned_request_prefers_ipv4() -> None:
    """When both IPv4 and IPv6 are resolved, the pinned URL uses IPv4."""
    result = await assert_url_allowed(
        _PUBLIC,
        _resolver=_resolver_for(
            "2606:2800:21f:cb07:6820:80da:af6b:8b2c", "93.184.216.34"
        ),
    )
    assert result.url == "https://93.184.216.34/server.jar"


async def test_pinned_request_ipv6_with_port() -> None:
    """An IPv6 address with a port is correctly bracketed."""
    result = await assert_url_allowed(
        "https://example.com:8443/server.jar",
        _resolver=_resolver_for("2606:2800:21f:cb07:6820:80da:af6b:8b2c"),
    )
    assert (
        result.url == "https://[2606:2800:21f:cb07:6820:80da:af6b:8b2c]:8443/server.jar"
    )
