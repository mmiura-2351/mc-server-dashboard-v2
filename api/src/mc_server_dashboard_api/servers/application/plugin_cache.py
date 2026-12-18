"""Content-addressed cache ingest helper (issue #1306).

Plugin/mod install use cases ingest the jar bytes into the content-addressed
cache before (or instead of) deploying them to the server's working set. Ingest
computes the SHA-256 content address and stores the blob once — identical
content across servers reuses the cached blob (dedup-on-ingest, in the store).

This is invisible to the user: the jar still materializes in each server's
working set through the :class:`FileStore` seam. The cache only deduplicates the
at-rest copy and feeds the Modrinth download cache.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import BinaryIO

from mc_server_dashboard_api.servers.application.spooled_upload import (
    hexdigest_off_loop,
    read_off_loop,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import (
    ByteStream,
    PluginCacheStore,
)


async def _bytes_stream(data: bytes) -> ByteStream:
    """Wrap ``bytes`` into an ``AsyncIterator[bytes]``."""

    yield data


async def ingest_into_cache(
    cache: PluginCacheStore, content: bytes | BinaryIO, *, rewrite: bool = False
) -> str:
    """Store jar ``content`` in the cache and return its SHA-256 content address.

    ``content`` is the jar's bytes, or a binary file holding it, such as an
    upload's spool, which is hashed and stored a chunk at a time from its start
    (issue #3365). The store dedups on its content key, so a second install of
    identical bytes skips the upload and reuses the cached blob. The hash runs off
    the event loop, since it takes seconds for a jar near the 512 MiB cap (issue
    #3936). With ``rewrite``, a blob already cached is written again, which
    restarts its store time (:meth:`PluginCacheStore.put`, issue #4987).
    """

    if isinstance(content, bytes):
        sha256 = (await asyncio.to_thread(hashlib.sha256, content)).hexdigest()
        await cache.put(sha256, _bytes_stream(content), rewrite=rewrite)
        return sha256
    sha256 = await hexdigest_off_loop(content, "sha256")
    await cache.put(sha256, read_off_loop(content), rewrite=rewrite)
    return sha256
