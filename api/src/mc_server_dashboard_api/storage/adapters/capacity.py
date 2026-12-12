"""Capacity probes for the store's filesystem (STORAGE.md Section 7.5, issue #4151).

``StatvfsCapacityProbe`` serves the ``fs`` and ``remote-fs`` backends, whose
root is a path on this host. ``SeaweedVolumeCapacityProbe`` serves the
``object`` backend when it is the bundled SeaweedFS: the volume server's
``GET /status`` reports a statfs of each of its data directories. Both measure
free space as ``df``'s ``Avail`` over its ``Size``, the scale SeaweedFS's
``-volume.minFreeSpace`` uses.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx2

from mc_server_dashboard_api import upstream_json
from mc_server_dashboard_api.storage.domain.capacity import (
    CapacityProbe,
    CapacityProbeError,
    CapacityReading,
)

# The volume server answers from a local statfs, so a slow answer is a sick one.
_TIMEOUT = httpx2.Timeout(5.0)

# The body also lists every volume on the server. One live answer, from a store
# with a few volumes, was 2566 bytes (issue #4151). 1 MiB is a ceiling against a
# runaway answer.
MAX_STATUS_BYTES = 1024 * 1024


class StatvfsCapacityProbe(CapacityProbe):
    """Read the filesystem that holds the fs store's root."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def name(self) -> str:
        return "fs"

    async def read(self) -> CapacityReading:
        try:
            stat = await asyncio.to_thread(os.statvfs, self._root)
        except OSError as exc:
            raise CapacityProbeError(f"statvfs({self._root}) failed: {exc}") from exc
        if stat.f_blocks == 0:
            # A pseudo filesystem such as /proc reports no size.
            raise CapacityProbeError(f"statvfs({self._root}) reported no size")
        return CapacityReading(
            total_bytes=stat.f_blocks * stat.f_frsize,
            free_bytes=stat.f_bavail * stat.f_frsize,
        )


class SeaweedVolumeCapacityProbe(CapacityProbe):
    """Read the SeaweedFS volume server's ``/status`` disk figures.

    The shape is ``DiskStatus`` in SeaweedFS's ``volume_server.pb.go``, written
    by ``statusHandler`` with ``encoding/json`` (read at tag 4.55; 4.56 has the
    same code). ``all`` is Blocks x Bsize and ``free`` is Bavail x Bsize. Every
    field is ``omitempty`` and a failed statfs is not reported, so a full disk
    drops ``free`` (read here as 0 free) and a failed statfs drops ``all`` (an
    error here).
    """

    def __init__(self, base_url: str) -> None:
        self._url = base_url.rstrip("/") + "/status"

    @property
    def name(self) -> str:
        return "seaweedfs"

    async def read(self) -> CapacityReading:
        try:
            async with httpx2.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client:
                async with client.stream("GET", self._url) as response:
                    if response.status_code != 200:
                        raise CapacityProbeError(
                            f"GET {self._url} answered {response.status_code}"
                        )
                    body = await _read_capped(response)
        except httpx2.HTTPError as exc:
            raise CapacityProbeError(f"GET {self._url} failed: {exc!r}") from exc
        return _disk_totals(body, self._url)


async def _read_capped(response: httpx2.Response) -> bytes:
    chunks = bytearray()
    async for chunk in response.aiter_bytes():
        chunks += chunk
        if len(chunks) > MAX_STATUS_BYTES:
            raise CapacityProbeError(
                f"GET {response.url} sent more than {MAX_STATUS_BYTES} bytes"
            )
    return bytes(chunks)


def _disk_totals(body: bytes, url: str) -> CapacityReading:
    """Sum ``all`` and ``free`` over the body's ``DiskStatuses``."""

    try:
        document = upstream_json.loads(body)
    except ValueError as exc:
        raise CapacityProbeError(f"GET {url} sent no JSON: {exc}") from exc
    disks = document.get("DiskStatuses") if isinstance(document, dict) else None
    if not isinstance(disks, list) or not disks:
        raise CapacityProbeError(f"GET {url} listed no DiskStatuses")
    total = free = 0
    for disk in disks:
        if not isinstance(disk, dict):
            raise CapacityProbeError(f"GET {url} sent a disk that is not an object")
        disk_total = disk.get("all", 0)
        disk_free = disk.get("free", 0)
        if not _is_count(disk_total) or not _is_count(disk_free) or disk_total == 0:
            raise CapacityProbeError(
                f"GET {url} reported no size for {disk.get('dir')!r}"
            )
        total += disk_total
        free += disk_free
    return CapacityReading(total_bytes=total, free_bytes=free)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0
