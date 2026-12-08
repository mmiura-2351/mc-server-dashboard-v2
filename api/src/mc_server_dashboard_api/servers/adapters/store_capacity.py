"""Adapters for the servers :class:`StoreCapacity` seam (issue #4151).

``WatchedStoreCapacity`` takes a reading from a storage :class:`CapacityProbe`
once a minute, on a lifespan task, and answers every reader from the last one,
so no request and no tick waits on the probe. A failed reading keeps the last
good one, which sets the level for :data:`STALE_AFTER_SECONDS`; after that the
level is ``unknown``. Each change of level is logged once: a WARNING on entering
``warn``, ``low`` or ``unknown``, an INFO on the return to ``ok``.

``UnmeasuredStoreCapacity`` stands for a backend with no probe (STORAGE.md
Section 7.5): always ``unknown``, with no probe named.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from mc_server_dashboard_api.core.adapters.periodic_runner import run_periodic
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.store_capacity import (
    REFUSE_BELOW_PERCENT,
    WARN_BELOW_PERCENT,
    CapacityLevel,
    CapacityStatus,
    StoreCapacity,
    classify,
)
from mc_server_dashboard_api.storage.domain.capacity import CapacityProbe

_LOG = logging.getLogger(__name__)

PROBE_INTERVAL_SECONDS = 60.0

# How long the last good reading still sets the level after probes start to fail.
STALE_AFTER_SECONDS = 300.0


@dataclass(frozen=True)
class _Reading:
    total_bytes: int
    free_bytes: int
    measured_at: dt.datetime
    # On the clock's monotonic scale, so a wall-clock step cannot age a reading.
    measured_monotonic: float


class WatchedStoreCapacity(StoreCapacity):
    """The last reading of ``probe``, refreshed by :meth:`probe_once`."""

    def __init__(self, probe: CapacityProbe, *, clock: Clock) -> None:
        self._probe = probe
        self._clock = clock
        self._last: _Reading | None = None
        # The level last logged; None until the first pass.
        self._logged: CapacityLevel | None = None

    def status(self) -> CapacityStatus:
        last = self._last
        if last is None:
            return CapacityStatus(level=CapacityLevel.UNKNOWN, probe=self._probe.name)
        age = self._clock.monotonic() - last.measured_monotonic
        level = (
            CapacityLevel.UNKNOWN
            if age > STALE_AFTER_SECONDS
            else classify(total_bytes=last.total_bytes, free_bytes=last.free_bytes)
        )
        return CapacityStatus(
            level=level,
            probe=self._probe.name,
            total_bytes=last.total_bytes,
            free_bytes=last.free_bytes,
            measured_at=last.measured_at,
        )

    async def probe_once(self) -> None:
        """Take one reading, then log a change of level. Never raises."""

        error: Exception | None = None
        try:
            reading = await self._probe.read()
        except Exception as exc:  # noqa: BLE001 - a failed reading keeps the last one
            error = exc
        else:
            self._last = _Reading(
                total_bytes=reading.total_bytes,
                free_bytes=reading.free_bytes,
                measured_at=self._clock.now(),
                measured_monotonic=self._clock.monotonic(),
            )
        self._log_change(self.status(), error)

    def _log_change(self, status: CapacityStatus, error: Exception | None) -> None:
        previous, self._logged = self._logged, status.level
        if status.level is previous:
            return
        if status.level is CapacityLevel.WARN:
            assert status.total_bytes is not None and status.free_bytes is not None
            _LOG.warning(
                "store capacity low: %s of %s bytes free (%s%%), below %s%%",
                status.free_bytes,
                status.total_bytes,
                _percent(status.free_bytes, status.total_bytes),
                WARN_BELOW_PERCENT,
            )
        elif status.level is CapacityLevel.LOW:
            assert status.total_bytes is not None and status.free_bytes is not None
            _LOG.warning(
                "store capacity low: %s of %s bytes free (%s%%), below %s%%;"
                " scheduled backups are skipped",
                status.free_bytes,
                status.total_bytes,
                _percent(status.free_bytes, status.total_bytes),
                REFUSE_BELOW_PERCENT,
            )
        elif status.level is CapacityLevel.UNKNOWN:
            since = (
                "the API started"
                if status.measured_at is None
                else status.measured_at.isoformat()
            )
            _LOG.warning(
                "store capacity unknown: no %s reading since %s; last error: %r",
                status.probe,
                since,
                error,
            )
        elif previous is not None:
            assert status.total_bytes is not None and status.free_bytes is not None
            _LOG.info(
                "store capacity ok: %s of %s bytes free (%s%%)",
                status.free_bytes,
                status.total_bytes,
                _percent(status.free_bytes, status.total_bytes),
            )


class UnmeasuredStoreCapacity(StoreCapacity):
    """A store with no capacity probe: the level is always ``unknown``."""

    def status(self) -> CapacityStatus:
        return CapacityStatus(level=CapacityLevel.UNKNOWN, probe=None)


async def run_store_capacity_loop(capacity: WatchedStoreCapacity) -> None:
    """Probe at once, then every :data:`PROBE_INTERVAL_SECONDS`, until cancelled."""

    await run_periodic(
        capacity.probe_once,
        tick_seconds=PROBE_INTERVAL_SECONDS,
        on_error=lambda: _LOG.exception("store capacity probe failed; continuing"),
        first_pass="immediately",
    )


def _percent(free_bytes: int, total_bytes: int) -> str:
    """Free space in percent, cut (not rounded) to two decimals: 14.996 is 14.99."""

    return f"{free_bytes * 10000 // total_bytes / 100:.2f}"
