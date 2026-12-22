"""The store's capacity probes read the right figures (issue #4151).

The SeaweedFS probe is driven over an httpx2 ``MockTransport``, with a body
recorded on 2026-12-08 from ``chrislusf/seaweedfs:4.55``, run on its own
(``weed server -dir=/data``, no network, no volume grown yet, hence
``Volumes`` null). Its full-disk variant follows ``DiskStatus`` in
``volume_server.pb.go`` at that tag (4.56 has the same code, and so does 4.57,
the version compose.yaml pins):
every field is ``omitempty``, so Bavail 0 drops ``free`` and ``percent_free``.
The fs probe's ``os.statvfs`` is replaced by fixed figures, so the test does
not race the other tests writing to the same filesystem.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import os
from pathlib import Path
from typing import Any

import httpx2
import pytest

from mc_server_dashboard_api.servers.adapters.store_capacity import (
    WatchedStoreCapacity,
)
from mc_server_dashboard_api.servers.domain.store_capacity import CapacityLevel
from mc_server_dashboard_api.storage.adapters.capacity import (
    SeaweedVolumeCapacityProbe,
    StatvfsCapacityProbe,
)
from mc_server_dashboard_api.storage.domain.capacity import CapacityProbeError
from tests.servers.fakes import FakeClock

_STATUS = (
    b'{"DiskStatuses":[{"dir":"/data","all":1053617840128,"used":681246248960,'
    b'"free":372371591168,"percent_free":35.342186,"percent_used":64.657814}],'
    b'"Version":"30GB 4.55 a98c9e271","Volumes":null}'
)


def _serve(monkeypatch: pytest.MonkeyPatch, body: bytes) -> list[str]:
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(200, content=body)

    transport = httpx2.MockTransport(handler)
    patched = functools.partial(httpx2.AsyncClient, transport=transport)
    monkeypatch.setattr(httpx2, "AsyncClient", patched)
    return requested


@pytest.mark.asyncio
async def test_seaweedfs_probe_reads_status_and_a_missing_free_is_a_full_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = _serve(monkeypatch, _STATUS)
    probe = SeaweedVolumeCapacityProbe("http://seaweedfs:8080")

    reading = await probe.read()

    assert requested == ["http://seaweedfs:8080/status"]
    assert reading.total_bytes == 1053617840128
    assert reading.free_bytes == 372371591168

    # A full disk: statfs reports Bavail 0, and ``omitempty`` drops ``free``.
    full: dict[str, Any] = json.loads(_STATUS)
    disk = full["DiskStatuses"][0]
    del disk["free"], disk["percent_free"]
    disk["used"], disk["percent_used"] = disk["all"], 100
    _serve(monkeypatch, json.dumps(full).encode())
    capacity = WatchedStoreCapacity(
        probe, clock=FakeClock(dt.datetime(2026, 12, 8, tzinfo=dt.UTC))
    )

    await capacity.probe_once()

    status = capacity.status()
    assert status.free_bytes == 0
    assert status.total_bytes == 1053617840128
    assert status.level is CapacityLevel.LOW


@pytest.mark.asyncio
async def test_a_status_body_nested_past_the_parser_is_a_failed_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``json.loads`` raises RecursionError, not ValueError, here (issue #4866).
    _serve(monkeypatch, b"[" * 200000 + b"]" * 200000)

    with pytest.raises(CapacityProbeError):
        await SeaweedVolumeCapacityProbe("http://seaweedfs:8080").read()


@pytest.mark.asyncio
async def test_statvfs_probe_reports_the_root_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[object] = []
    # f_bsize, f_frsize, f_blocks, f_bfree, f_bavail, f_files, f_ffree, f_favail,
    # f_flag, f_namemax. Bavail is below Bfree (root's reserve) and Frsize is not
    # Bsize, so only Blocks x Frsize and Bavail x Frsize give these totals.
    figures = os.statvfs_result((4096, 1024, 1000, 300, 200, 0, 0, 0, 0, 255))

    def statvfs(path: object) -> os.statvfs_result:
        asked.append(path)
        return figures

    monkeypatch.setattr(os, "statvfs", statvfs)

    reading = await StatvfsCapacityProbe(tmp_path).read()

    assert asked == [tmp_path]
    assert reading.total_bytes == 1000 * 1024
    assert reading.free_bytes == 200 * 1024


@pytest.mark.asyncio
async def test_a_filesystem_with_no_blocks_is_a_failed_reading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A pseudo filesystem such as /proc reports 0 blocks: no size to judge by.
    figures = [os.statvfs_result((4096, 4096, 1000, 100, 100, 0, 0, 0, 0, 255))]
    monkeypatch.setattr(os, "statvfs", lambda _path: figures[0])
    probe = StatvfsCapacityProbe(tmp_path)
    clock = FakeClock(dt.datetime(2026, 12, 8, tzinfo=dt.UTC))
    capacity = WatchedStoreCapacity(probe, clock=clock)
    await capacity.probe_once()

    figures[0] = os.statvfs_result((4096, 4096, 0, 0, 0, 0, 0, 0, 0, 255))
    with pytest.raises(CapacityProbeError):
        await probe.read()

    # Like any failed reading: the last good one holds, then the level is unknown.
    await capacity.probe_once()
    held = capacity.status()
    assert held.level is CapacityLevel.WARN
    assert held.total_bytes == 1000 * 4096
    clock.advance_monotonic(301)
    await capacity.probe_once()
    assert capacity.status().level is CapacityLevel.UNKNOWN
