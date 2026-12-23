"""Retry + TTL cache over a :class:`JsonFetcher` (FR-VER-2).

An **in-process TTL cache** of the last-good payload per URL, read in two ways.

- ``get_json`` / ``get_text`` ask the upstream first, with a bounded, jittered retry
  budget; on success they refresh the cache and return. If the budget is spent, they
  serve the last-good cached payload when one is still within its TTL, so a transient
  source outage degrades gracefully rather than failing the whole catalog.
- ``get_json_cached`` / ``get_text_cached`` answer from an entry within its TTL at once
  and refresh it in the background, so a listing does not wait for an outside host.
  Without such an entry they are ``get_json`` / ``get_text``.

When the budget is spent and no usable entry is left, the failure surfaces as a
:class:`CatalogUnavailableError` (a ``VersionError``), which the edge turns into a 503,
so an outage never leaks a bare ``FetchError`` out as a 500. A 404 that a foreground
fetch gets surfaces as :class:`FetchNotFoundError`, with a cached entry or without, so
each catalog can tell an unknown version from an outage.

Every read answered at once from the cache starts a refresh, unless one is already
running for that URL. That asks the upstream no more often than a fetch per read would.
While the refreshes succeed, an answer is as old as the read before it, not as old as
the TTL allows. A failed refresh, a 404 included, keeps the entry, whose TTL runs on
from its last good fetch.

A read that passes ``validate`` caches a payload only once ``validate`` accepts it, so a
200 whose body the catalog cannot parse does not replace a good entry: a refresh that
gets one fails like any other, and a foreground read raises the reader's error. Every
read of a listing URL passes it.

The cache is deliberately *not* persisted to Storage: the manifest payloads are small
and cheap to fetch again. A cold process with the source down therefore cannot list or
resolve until the source recovers; a server whose recorded JAR is still in the pool
starts from that JAR all the same.

The clock, the sleeper and the jitter are injected so tests are deterministic. Left at
their defaults, ``sleep`` waits for nothing and ``jitter`` scales by 1.0; the app wiring
passes real ones.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from mc_server_dashboard_api.versions.domain.cache import CacheInvalidator
from mc_server_dashboard_api.versions.domain.errors import (
    CatalogUnavailableError,
    UnknownVersionError,
)
from mc_server_dashboard_api.versions.domain.fetcher import (
    FetchError,
    FetchNotFoundError,
    JsonFetcher,
)

_LOG = logging.getLogger(__name__)

_Payload = TypeVar("_Payload")


@dataclass
class _CacheEntry:
    payload: object
    stored_monotonic: float


@dataclass
class RetryCachingFetcher(JsonFetcher, CacheInvalidator):
    """Wrap a :class:`JsonFetcher` with bounded jittered retry + TTL cache.

    ``attempts`` is the total number of upstream tries (>= 1). ``base_delay`` and
    ``max_delay`` bound the exponential backoff between tries; the actual sleep is
    ``min(max_delay, base_delay * 2**(try-1))`` scaled by one ``jitter`` draw per try.
    The app wiring draws from ``[0.5, 1.5]`` so concurrent callers do not retry in
    lockstep. ``cache_ttl`` is how long a last-good payload may answer a cached read, or
    serve as a fallback after a failed fetch. ``aclose`` ends the background refreshes.
    """

    inner: JsonFetcher
    attempts: int = 3
    base_delay: float = 0.2
    max_delay: float = 2.0
    cache_ttl: float = 3600.0
    sleep: Callable[[float], Awaitable[None]] | None = None
    monotonic: Callable[[], float] = time.monotonic
    jitter: Callable[[], float] = field(default=lambda: 1.0)
    _cache: dict[str, _CacheEntry] = field(default_factory=dict)
    # The refresh running for each URL; holding the task keeps it from the GC.
    _refreshes: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    # How often ``invalidate`` ran, so a fetch it overtook does not store.
    _invalidations: int = 0

    async def get_json(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        return await self._fetch_or_fall_back(url, self.inner.get_json, validate)

    async def get_text(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        # Raw-text documents (the Forge maven-metadata.xml) flow through the same
        # retry + TTL-cache fallback as JSON; the cached value is the text body.
        payload = await self._fetch_or_fall_back(url, self.inner.get_text, validate)
        assert isinstance(payload, str)
        return payload

    async def get_json_cached(
        self, url: str, validate: Callable[[object], object] | None = None
    ) -> object:
        return await self._cached_or_fetch(url, self.inner.get_json, validate)

    async def get_text_cached(
        self, url: str, validate: Callable[[str], object] | None = None
    ) -> str:
        payload = await self._cached_or_fetch(url, self.inner.get_text, validate)
        assert isinstance(payload, str)
        return payload

    async def _cached_or_fetch(
        self,
        url: str,
        fetch: Callable[[str], Awaitable[_Payload]],
        validate: Callable[[_Payload], object] | None,
    ) -> object:
        cached = self._fresh_cache(url)
        if cached is None:
            return await self._fetch_or_fall_back(url, fetch, validate)
        if url not in self._refreshes:
            refresh = asyncio.create_task(self._refresh(url, fetch, validate))
            self._refreshes[url] = refresh
            refresh.add_done_callback(lambda _: self._refreshes.pop(url))
        return cached.payload

    async def _refresh(
        self,
        url: str,
        fetch: Callable[[str], Awaitable[_Payload]],
        validate: Callable[[_Payload], object] | None,
    ) -> None:
        try:
            await self._fetch(url, fetch, validate)
        except (FetchError, UnknownVersionError) as exc:
            _LOG.warning(
                "background refresh of %s failed; keeping the cached payload: %s",
                url,
                exc,
            )

    async def _fetch_or_fall_back(
        self,
        url: str,
        fetch: Callable[[str], Awaitable[_Payload]],
        validate: Callable[[_Payload], object] | None,
    ) -> object:
        try:
            return await self._fetch(url, fetch, validate)
        except FetchNotFoundError:
            # A 404 is definitive ("this resource does not exist"), not a transient
            # outage, so no cached entry stands in for it. Each catalog adapter
            # translates it: an unknown version, or an unusable source when the URL is a
            # listing.
            raise
        except FetchError as exc:
            cached = self._fresh_cache(url)
            if cached is not None:
                return cached.payload
            # Retry budget spent with no usable cache: raise the typed domain error,
            # which the edge maps to a 503 (FR-VER-2), not a bare FetchError, which
            # would be a 500.
            raise CatalogUnavailableError(str(exc)) from exc

    async def _fetch(
        self,
        url: str,
        fetch: Callable[[str], Awaitable[_Payload]],
        validate: Callable[[_Payload], object] | None,
    ) -> _Payload:
        """Fetch ``url`` within the retry budget and cache the payload.

        ``validate`` runs first, and its error leaves the cache as it was.
        """

        invalidations = self._invalidations
        last_error: FetchError | None = None
        for attempt in range(self.attempts):
            try:
                payload = await fetch(url)
            except FetchNotFoundError:
                # Definitive, so retrying won't help.
                raise
            except FetchError as exc:
                last_error = exc
                if attempt + 1 < self.attempts:
                    await self._backoff(attempt)
                continue
            if validate is not None:
                validate(payload)
            if invalidations == self._invalidations:
                self._cache[url] = _CacheEntry(
                    payload=payload, stored_monotonic=self.monotonic()
                )
            return payload
        assert last_error is not None
        raise last_error

    def invalidate(self, predicate: Callable[[str], bool]) -> int:
        """Drop every cached entry whose URL matches ``predicate``.

        The manual-refresh seam. With its entry gone, the next read of a URL is a live
        fetch, and a source that is down fails that read. A fetch already running does
        not store its payload: it may have read the source before the caller asked.
        Returns how many entries were dropped so the refresh can report what it
        invalidated.
        """

        self._invalidations += 1
        to_drop = [url for url in self._cache if predicate(url)]
        for url in to_drop:
            del self._cache[url]
        return len(to_drop)

    async def aclose(self) -> None:
        """Cancel the background refreshes and wait for them to end."""

        refreshes = list(self._refreshes.values())
        for refresh in refreshes:
            refresh.cancel()
        await asyncio.gather(*refreshes, return_exceptions=True)

    def _fresh_cache(self, url: str) -> _CacheEntry | None:
        entry = self._cache.get(url)
        if entry is None:
            return None
        if self.monotonic() - entry.stored_monotonic > self.cache_ttl:
            return None
        return entry

    async def _backoff(self, attempt: int) -> None:
        delay = min(self.max_delay, self.base_delay * (2**attempt)) * self.jitter()
        if self.sleep is not None:
            await self.sleep(delay)
