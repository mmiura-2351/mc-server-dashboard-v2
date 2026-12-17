"""Storage Port for the content-addressed plugin/mod jar cache (issue #1306).

A blob store for the ``plugin-cache/`` namespace in object storage, keyed by the
SHA-256 content address of the jar bytes. The cache sits behind plugin ingest:
identical content is stored once and reused across servers, and a Modrinth
version downloaded once is served from the cache for later per-server installs.

The store is invisible to the user — the jar still materializes in each server's
working set via the :class:`FileStore` seam; this only deduplicates the at-rest
copy and short-circuits redundant downloads.
"""

from __future__ import annotations

import abc
import datetime as dt
from collections.abc import AsyncIterator
from dataclasses import dataclass

ByteStream = AsyncIterator[bytes]


@dataclass(frozen=True)
class CacheEntry:
    """One cached blob's content key, size, and store time (the GC's unit).

    Mirrors :class:`~...versions.domain.jar_pool.PoolEntry`: ``sha256`` is the
    content key, ``size_bytes`` feeds the freed-bytes accounting, and
    ``modified_at`` (UTC, timezone-aware) is what the GC's safety window
    compares against ``now``.
    """

    sha256: str
    size_bytes: int
    modified_at: dt.datetime


class PluginCacheStore(abc.ABC):
    """Port: content-addressed blob storage for cached plugin/mod jars.

    Every method raises ``PluginCacheStorageUnavailableError`` when the store
    itself could not serve the request (issue #3233) -- :meth:`open` on the
    iteration that hit it, like its miss.
    """

    @abc.abstractmethod
    async def put(
        self, sha256: str, stream: ByteStream, *, rewrite: bool = False
    ) -> None:
        """Store a jar blob under its content address (idempotent dedup).

        A blob already cached is left as it is, its store time with it, unless
        ``rewrite``: then it is written again, which restarts its store time,
        the age the GC's safety window reads (issue #4987).
        """

    @abc.abstractmethod
    def open(self, sha256: str) -> ByteStream:
        """Open a read stream over a cached jar.

        Performs no I/O itself: a missing blob raises
        ``PluginCacheBlobNotFoundError`` on the first iteration (issue #2338).
        """

    @abc.abstractmethod
    async def list_entries(self) -> list[CacheEntry]:
        """Enumerate cached blobs with key, size, and store time (the GC)."""

    @abc.abstractmethod
    async def delete(self, sha256: str) -> None:
        """Remove a cached blob by content key. Idempotent (no error if absent).

        Raises ``PluginCacheStorageUnreachableError``, the narrower type, when the
        store gave no answer at all (issue #3871).
        """
