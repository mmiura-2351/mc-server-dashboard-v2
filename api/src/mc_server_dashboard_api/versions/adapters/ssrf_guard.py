"""SSRF guard for outbound catalog fetches.

A fetch is refused unless the URL uses HTTPS and its host resolves only to global
(public) addresses, so a compromised or user-influenced catalog URL cannot reach a
private/loopback/link-local target. The versions JSON and JAR fetchers apply it, and so
do the servers context's Modrinth and GeyserMC downloads and its Mojang player lookup.

DNS-rebinding is defeated by pinning the resolved IP into the request URL so the
subsequent HTTP client connection goes to the already-validated address rather than
re-resolving the hostname.

The guard has no host allowlist: the version sources (Mojang / PaperMC / Fabric /
Forge / NeoForge) and their download CDNs are public but not a closed, enumerable set,
so an allowlist would break version installs. Modrinth and GeyserMC downloads add one on
top (``servers/adapters/catalog_ssrf.py``).

The versions fetchers do not follow redirects (httpx2 defaults ``follow_redirects`` to
``False`` and neither fetcher overrides it), so validating the single requested URL is
sufficient: there are no redirect hops to re-validate.
"""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlparse, urlunparse

import httpx2


class BlockedHostError(Exception):
    """A URL was refused by the SSRF guard.

    It does not parse, it is not HTTPS, its host is missing, invalid or unresolvable, or
    an address of the host is private/reserved.
    """


@dataclasses.dataclass(frozen=True, slots=True)
class PinnedRequest:
    """A validated request with the hostname replaced by its resolved IP.

    Callers pass *url*, *headers*, and *extensions* to the HTTP client so the
    connection goes to the already-validated address (no second DNS lookup) while
    TLS SNI and the ``Host`` header still carry the original hostname.
    """

    url: str
    headers: dict[str, str]
    extensions: dict[str, str]


async def _async_resolve_host(hostname: str) -> list[str]:
    """Resolve *hostname* without blocking the event loop.

    Uses ``loop.getaddrinfo``, which delegates to the executor internally.
    """
    loop = asyncio.get_running_loop()
    results = await loop.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    return list({str(addr[4][0]) for addr in results})


async def assert_url_allowed(
    url: str,
    *,
    _resolver: Callable[[str], list[str]] | None = None,
) -> PinnedRequest:
    """Validate *url* and return a :class:`PinnedRequest` pinned to the resolved IP.

    The URL must use HTTPS, its hostname must be a valid ASCII host name, and it
    must not resolve to a private, loopback, link-local, or otherwise non-global
    address (``ip.is_global``).

    The returned :class:`PinnedRequest` replaces the hostname with the resolved
    IP so callers connect to the validated address, closing the DNS-rebinding
    TOCTOU window.
    """
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise BlockedHostError(f"malformed URL: {url}") from exc
    if parsed.scheme != "https":
        raise BlockedHostError(f"URL must use HTTPS: {url}")
    hostname = parsed.hostname
    if not hostname:
        raise BlockedHostError(f"URL has no host: {url}")
    # The hostname travels in the Host header and SNI, which must be ASCII: only
    # the A-label (``xn--``) form of an internationalised name is accepted, so
    # resolution, Host, and SNI never disagree on how a U-label is encoded.
    if not hostname.isascii():
        raise BlockedHostError(f"host must be ASCII (IDNA A-label form): {url}")
    if not hostname.isprintable():
        # The resolver reads a name up to a NUL, so the address checked would be that of
        # another name than the one in the Host header and SNI.
        raise BlockedHostError(f"invalid host name: {hostname!r}")
    try:
        hostname.encode("idna")
    except UnicodeError as exc:
        raise BlockedHostError(f"invalid host name: {hostname}") from exc
    try:
        if _resolver is not None:
            addrs = _resolver(hostname)
        else:
            addrs = await _async_resolve_host(hostname)
    except (socket.gaierror, OSError) as exc:
        raise BlockedHostError(f"DNS resolution failed for {hostname}") from exc
    if not addrs:
        raise BlockedHostError(f"DNS resolution for {hostname} returned no addresses")
    for addr in addrs:
        ip = ipaddress.ip_address(addr)
        if not ip.is_global:
            raise BlockedHostError(
                f"host {hostname} resolved to private/reserved IP: {addr}"
            )

    # Pin to the first IPv4 address; fall back to the first IPv6 if none.
    pinned_addr = next((a for a in addrs if ":" not in a), addrs[0])
    host = f"[{pinned_addr}]" if ":" in pinned_addr else pinned_addr
    netloc = host if port is None else f"{host}:{port}"
    pinned_url = urlunparse(parsed._replace(netloc=netloc))
    try:
        # The client refuses some URLs that urlparse takes, such as one with a control
        # character, and its error is no HTTPError.
        httpx2.URL(pinned_url)
    except httpx2.InvalidURL as exc:
        raise BlockedHostError(f"malformed URL: {url}") from exc
    return PinnedRequest(
        url=pinned_url,
        headers={"Host": hostname},
        extensions={"sni_hostname": hostname},
    )
