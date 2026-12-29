"""Stream a server's client mod jars into a single zip with bounded memory.

Jars can be large (up to the 512 MiB upload cap each), so the archive is built
incrementally: each jar is read from the content-addressed
:class:`PluginCacheStore` in chunks and written through
:meth:`zipfile.ZipFile.open`, and the zip bytes produced are yielded as they
accumulate. No whole jar, and no whole archive, is held in memory.

The archive is written into a **non-seekable** sink (:class:`_StreamSink`).
A seekable sink cannot be drained mid-write: ``ZipFile`` writes a placeholder
local header, then seeks backward to patch the CRC-32 and sizes when the entry
closes -- draining the buffer in between discards the bytes it later seeks into
and corrupts the archive. A non-seekable sink forces ``ZipFile`` onto the
data-descriptor path: CRC/size are emitted in a trailing record after each
entry's data and ``ZipFile`` never seeks back, so the sink can be drained safely.

Entries are stored uncompressed (:data:`zipfile.ZIP_STORED`): mod jars are
already-compressed zips, so deflating them again spends CPU for ~0% gain.

Two client mods can share a ``filename`` (the basename of distinct entries).
Identical entry names would silently corrupt the archive, so colliding names are
de-duplicated by inserting a counter before the extension
(``sodium.jar`` -> ``sodium (1).jar``).

The ``.mrpack`` download names its jars the same way and streams the ones it
embeds, with its index, through :func:`stream_zip` too.
"""

from __future__ import annotations

import os
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import cast

from mc_server_dashboard_api.servers.domain.errors import (
    PluginCacheBlobNotFoundError,
    PluginJarsMissingError,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    ServerPlugin,
    sanitize_plugin_filename,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore


class _StreamSink:
    """Non-seekable sink that buffers the zip bytes ``ZipFile`` writes.

    Reporting ``seekable() -> False`` (and providing no ``seek``) forces
    ``ZipFile`` onto the data-descriptor path, so it never seeks backward and the
    buffer can be drained between writes. ``tell`` tracks the running byte count,
    which ``ZipFile`` needs for central-directory offsets.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._position = 0

    def write(self, b: bytes, /) -> int:
        self._buffer += b
        self._position += len(b)
        return len(b)

    def tell(self) -> int:
        return self._position

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def seekable(self) -> bool:
        return False

    def drain(self) -> bytes:
        """Return the buffered bytes and clear the buffer."""

        chunk = bytes(self._buffer)
        self._buffer.clear()
        return chunk


def _unique_name(name: str, used: set[str]) -> str:
    """Return ``name`` if unused, else a counter-suffixed variant.

    ``sodium.jar`` -> ``sodium (1).jar`` -> ``sodium (2).jar`` ... The chosen
    name is recorded in ``used`` so the next caller sees it as taken.
    """

    if name not in used:
        used.add(name)
        return name
    stem, ext = os.path.splitext(name)
    counter = 1
    while True:
        candidate = f"{stem} ({counter}){ext}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        counter += 1


@dataclass(frozen=True)
class ClientJar:
    """A client mod's jar: its row, the content address of its bytes (``None``
    when its row names no cached jar), and its path: the one the client modpack gives
    it, ``mods/<name>``, or the member's name in an archive that puts it elsewhere."""

    plugin: ServerPlugin
    sha256: str | None
    path: str


def client_jars(plugins: list[ServerPlugin]) -> list[ClientJar]:
    """The jar of each of ``plugins``, at the path the client modpack gives it.

    The name is the plugin's (collision-deduplicated) ``filename``, so the zip and
    the ``.mrpack`` name each jar alike.
    """

    used_names: set[str] = set()
    return [
        ClientJar(
            plugin=plugin,
            sha256=plugin.sha256,
            path="mods/"
            + _unique_name(sanitize_plugin_filename(plugin.filename), used_names),
        )
        for plugin in plugins
    ]


def stream_client_modpack(
    cache: PluginCacheStore, plugins: list[ServerPlugin]
) -> AsyncIterator[bytes]:
    """Yield a zip archive of ``plugins`` jars, drained as it is built.

    Each jar is read from the content-addressed ``cache`` (keyed by the plugin's
    ``sha256``) at the path :func:`client_jars` gives it.
    """

    return stream_zip(cache, client_jars(plugins))


async def stream_zip(
    cache: PluginCacheStore,
    jars: Sequence[ClientJar],
    extra: Sequence[tuple[str, bytes]] = (),
) -> AsyncGenerator[bytes, None]:
    """Yield a zip archive of ``jars``, then ``extra``, drained as it is built.

    Each of ``jars`` is a member at its path, its bytes read from ``cache`` in chunks.
    The sink is drained after every chunk so peak
    memory stays near one chunk regardless of jar size. Each of ``extra`` is a
    member's name beside its bytes, already in memory.

    Those of ``jars`` the cache does not hold are one :class:`PluginJarsMissingError`
    before the first chunk, so that a download can still answer a status naming them.
    One that goes missing later is the same error when its turn comes.
    """

    held = {entry.sha256 for entry in await cache.list_entries()} if jars else set()
    missing = [jar.plugin for jar in jars if jar.sha256 not in held]
    if missing:
        raise PluginJarsMissingError(missing)
    cached = [(jar, jar.sha256) for jar in jars if jar.sha256 is not None]
    sink = _StreamSink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED) as zf:
        for jar, sha256 in cached:
            # Closed explicitly: ``async for`` does not forward a close, so a
            # download closed while a jar is open would otherwise leave that
            # blob's stream — and its store client — to the garbage collector.
            blob = cast("AsyncGenerator[bytes, None]", cache.open(sha256))
            try:
                async with aclosing(blob):
                    with zf.open(jar.path, "w") as entry:
                        async for chunk in blob:
                            entry.write(chunk)
                            yield sink.drain()
            except PluginCacheBlobNotFoundError as exc:
                raise PluginJarsMissingError([jar.plugin]) from exc
        for name, data in extra:
            with zf.open(name, "w") as entry:
                entry.write(data)
    # Flush the central directory written by ZipFile.__exit__.
    remaining = sink.drain()
    if remaining:
        yield remaining
