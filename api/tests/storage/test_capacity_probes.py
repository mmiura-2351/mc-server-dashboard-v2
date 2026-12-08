"""The store's capacity probes read the right figures (issue #4151).

The SeaweedFS probe is driven over an httpx2 ``MockTransport``. Its body is not
a recording: it is built from ``DiskStatus`` in SeaweedFS's
``volume_server.pb.go`` and ``statusHandler`` at tag 4.55, the version
compose.yaml pins (4.56 has the same code), with figures from a live 4.41 answer
on the canonical host. ``disk_type`` is absent because a plain ``-dir`` is the
HDD type, whose name is empty, and ``Volumes`` is trimmed. The fs probe's
``os.statvfs`` is replaced by fixed figures, so the test does not race the
other tests writing to the same filesystem.
"""

from __future__ import annotations

import copy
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
from tests.servers.fakes import FakeClock

_STATUS: dict[str, Any] = {
    "DiskStatuses": [
        {
            "dir": "/data",
            "all": 1053617840128,
            "used": 534433890304,
            "free": 519183949824,
            "percent_free": 49.276,
            "percent_used": 50.724,
        }
    ],
    "Version": "30GB 4.55",
    "Volumes": [],
}


def _serve(monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> list[str]:
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(200, content=json.dumps(body).encode())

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
    assert reading.free_bytes == 519183949824

    # A full disk: statfs reports Bavail 0, and ``omitempty`` drops ``free``.
    full = copy.deepcopy(_STATUS)
    del full["DiskStatuses"][0]["free"]
    _serve(monkeypatch, full)
    capacity = WatchedStoreCapacity(
        probe, clock=FakeClock(dt.datetime(2026, 12, 8, tzinfo=dt.UTC))
    )

    await capacity.probe_once()

    status = capacity.status()
    assert status.free_bytes == 0
    assert status.total_bytes == 1053617840128
    assert status.level is CapacityLevel.WARN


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
