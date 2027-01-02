"""Content-addressed cache ingest helper for plugin and mod jars.

A jar's cache key is its SHA-256, so servers with the same jar share one cached
blob.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import BinaryIO, cast

from mc_server_dashboard_api.servers.application.spooled_upload import (
    hexdigest_off_loop,
    read_off_loop,
)
from mc_server_dashboard_api.servers.domain.errors import PluginCacheBlobNotFoundError
from mc_server_dashboard_api.servers.domain.plugin_cache_store import (
    ByteStream,
    PluginCacheStore,
)


async def _bytes_stream(data: bytes) -> ByteStream:
    yield data


async def ingest_into_cache(
    cache: PluginCacheStore, content: bytes | BinaryIO, *, rewrite: bool = False
) -> str:
    """Store jar ``content`` in the cache and return its SHA-256 content address.

    ``content`` is the jar's bytes, or a binary file holding it, such as an
    upload's spool, which is hashed and stored a chunk at a time from its start.
    The hash runs off the event loop, since it takes seconds for a jar near the
    512 MiB cap. With ``rewrite``, a blob already cached is written again, which
    restarts its store time (:meth:`PluginCacheStore.put`).
    """

    if isinstance(content, bytes):
        sha256 = (await asyncio.to_thread(hashlib.sha256, content)).hexdigest()
        await cache.put(sha256, _bytes_stream(content), rewrite=rewrite)
        return sha256
    sha256 = await hexdigest_off_loop(content, "sha256")
    await cache.put(sha256, read_off_loop(content), rewrite=rewrite)
    return sha256


async def holds_blob(cache: PluginCacheStore, sha256: str) -> bool:
    """Whether ``cache`` holds the blob ``sha256``, read to its first chunk only."""

    blob = cast("AsyncGenerator[bytes, None]", cache.open(sha256))
    try:
        async with aclosing(blob):
            await anext(blob, b"")
    except PluginCacheBlobNotFoundError:
        return False
    return True


async def holds_intact_blob(cache: PluginCacheStore, sha256: str) -> bool:
    """Whether ``cache`` holds the blob ``sha256`` whole: read to its end, its bytes
    hash to ``sha256``.

    A step that deletes the last other copy of a jar asks this. A blob whose read
    fails part-way raises ``PluginCacheStorageUnavailableError``, as an outage does:
    one failed read cannot tell the two apart. The hash runs a chunk at a time off
    the event loop, since a jar can be near the 512 MiB cap.
    """

    hasher = hashlib.sha256()
    blob = cast("AsyncGenerator[bytes, None]", cache.open(sha256))
    try:
        async with aclosing(blob):
            async for chunk in blob:
                await asyncio.to_thread(hasher.update, chunk)
    except PluginCacheBlobNotFoundError:
        return False
    return hasher.hexdigest() == sha256
