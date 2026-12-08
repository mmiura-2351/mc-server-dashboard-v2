"""The store capacity watch and its admin endpoint (issue #4151).

The watch is driven pass by pass with a fake probe and a fake clock; the
endpoint reads a watch over a fake probe through the shared app.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.dependencies import get_current_user, get_store_capacity
from mc_server_dashboard_api.servers.adapters import store_capacity
from mc_server_dashboard_api.servers.adapters.store_capacity import (
    WatchedStoreCapacity,
)
from mc_server_dashboard_api.servers.domain.store_capacity import CapacityLevel
from mc_server_dashboard_api.storage.domain.capacity import (
    CapacityProbe,
    CapacityProbeError,
    CapacityReading,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import FakeClock

_NOW = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC)


class _FakeProbe(CapacityProbe):
    """Answers with ``reading``, or fails while it is ``None``."""

    def __init__(self, reading: CapacityReading | None) -> None:
        self.reading = reading

    @property
    def name(self) -> str:
        return "fake"

    async def read(self) -> CapacityReading:
        if self.reading is None:
            raise CapacityProbeError("no answer")
        return self.reading


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == store_capacity.__name__ and record.levelno == logging.WARNING
    ]


@pytest.mark.asyncio
async def test_a_failed_probe_holds_the_level_five_minutes_and_each_entry_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=store_capacity.__name__)
    clock = FakeClock(_NOW)
    probe = _FakeProbe(CapacityReading(total_bytes=1000, free_bytes=100))
    capacity = WatchedStoreCapacity(probe, clock=clock)

    # Entering warn logs one WARNING, however many probes stay there.
    for _ in range(3):
        await capacity.probe_once()
        clock.advance_monotonic(60)
    assert capacity.status().level is CapacityLevel.WARN
    assert len(_warnings(caplog)) == 1

    # The probe fails from here on. The last reading is 60 s old so far.
    probe.reading = None
    clock.advance_monotonic(240)  # 300 s: the last reading still holds.
    await capacity.probe_once()
    held = capacity.status()
    assert held.level is CapacityLevel.WARN
    assert held.free_bytes == 100
    assert held.measured_at == _NOW
    assert len(_warnings(caplog)) == 1

    clock.advance_monotonic(1)  # Past 5 minutes: unknown, warned once.
    await capacity.probe_once()
    await capacity.probe_once()
    assert capacity.status().level is CapacityLevel.UNKNOWN
    assert capacity.status().measured_at == _NOW
    warnings = _warnings(caplog)
    assert len(warnings) == 2
    assert "store capacity unknown" in warnings[1]


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _answer(client: TestClient, *, admin: bool, free_bytes: int) -> httpx2.Response:
    """GET the endpoint as an admin or a member, over a watch read at ``free_bytes``."""

    capacity = WatchedStoreCapacity(
        _FakeProbe(CapacityReading(total_bytes=1000, free_bytes=free_bytes)),
        clock=FakeClock(_NOW),
    )
    asyncio.run(capacity.probe_once())
    app = _shared_app
    app.dependency_overrides[get_current_user] = lambda: make_user(
        is_platform_admin=admin
    )
    app.dependency_overrides[get_store_capacity] = lambda: capacity
    return client.get("/api/storage/capacity")


def test_capacity_endpoint_answers_admins_with_the_level() -> None:
    client = enter_client(TestClient(_shared_app))

    below = _answer(client, admin=True, free_bytes=149)
    assert below.status_code == 200
    assert below.json() == {
        "level": "warn",
        "probe": "fake",
        "total_bytes": 1000,
        "free_bytes": 149,
        "measured_at": "2026-12-08T12:00:00Z",
        "warn_below_percent": 15,
        "refuse_below_percent": 10,
    }

    at = _answer(client, admin=True, free_bytes=150)
    assert at.status_code == 200
    assert at.json()["level"] == "ok"

    assert _answer(client, admin=True, free_bytes=99).json()["level"] == "low"
    assert _answer(client, admin=True, free_bytes=100).json()["level"] == "warn"

    assert _answer(client, admin=False, free_bytes=150).status_code == 403
