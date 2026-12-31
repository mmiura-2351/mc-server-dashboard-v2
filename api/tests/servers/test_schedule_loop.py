"""The schedule loop's shutdown drain.

On shutdown the loop takes no further tick, the runs in flight get up to the
drain to finish, and only the runs still going after it are cancelled. Driven
with a fake runner and real waits of a few hundredths of a second.
"""

from __future__ import annotations

import asyncio
import logging
from typing import cast

import pytest

from mc_server_dashboard_api.servers.adapters import schedule_loop
from mc_server_dashboard_api.servers.adapters.schedule_loop import (
    drain_schedule_loop,
    run_schedule_loop,
)
from mc_server_dashboard_api.servers.application.schedule_runner import RunScheduleTick

# Far longer than any test here takes, so a wait on it never ends one.
_LONG = 3600.0


class _Runner:
    """Counts its ticks; with ``hold`` set, its first tick starts a run that waits
    for ``release``.

    A tick does not wait for the run it starts, as a real one does not. Each tick
    yields to the event loop once, as a real one does, so a loop that keeps
    ticking after its stop cannot starve the tests' own timeouts.
    """

    def __init__(self, *, hold: bool = False) -> None:
        self._hold = hold
        self._run: asyncio.Task[None] | None = None
        self.started = 0
        self.finished = 0
        self.cancelled = 0
        self.in_run = asyncio.Event()
        self.release = asyncio.Event()

    async def tick(self) -> None:
        self.started += 1
        await asyncio.sleep(0)
        if self._hold and self._run is None:
            self._run = asyncio.create_task(self._held())

    async def _held(self) -> None:
        self.in_run.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.finished += 1

    async def send_warnings(self) -> None:
        await asyncio.sleep(0)

    async def wait_for_runs(self) -> None:
        if self._run is not None:
            await asyncio.wait({self._run})

    async def cancel_runs(self) -> None:
        if self._run is not None:
            self._run.cancel()
        await self.wait_for_runs()


def _start(
    runner: _Runner, *, tick_seconds: float
) -> tuple[asyncio.Task[None], asyncio.Event]:
    stopping = asyncio.Event()
    loop = asyncio.create_task(
        run_schedule_loop(
            cast(RunScheduleTick, runner), tick_seconds=tick_seconds, stopping=stopping
        )
    )
    return loop, stopping


def _drain_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == schedule_loop.__name__
    ]


async def test_a_loop_stopped_between_ticks_takes_no_further_tick() -> None:
    runner = _Runner()
    loop, stopping = _start(runner, tick_seconds=_LONG)

    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=_LONG)

    assert loop.done() and not loop.cancelled()
    assert runner.started == 0


async def test_an_idle_loop_with_no_drain_ends_without_a_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The default, and the path of every ordinary shutdown.
    caplog.set_level(logging.INFO)
    runner = _Runner()
    loop, stopping = _start(runner, tick_seconds=_LONG)
    # The loop is asleep, waiting for its next tick.
    await asyncio.sleep(0)

    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=0)

    assert loop.done() and not loop.cancelled()
    assert runner.started == 0
    assert [level for level, _ in _drain_lines(caplog)] == [logging.INFO] * 2


async def test_a_loop_stopped_mid_run_takes_no_tick_after_it() -> None:
    runner = _Runner(hold=True)
    loop, stopping = _start(runner, tick_seconds=0.01)
    await asyncio.wait_for(runner.in_run.wait(), 5)

    drain = asyncio.create_task(
        drain_schedule_loop(loop, stopping, drain_seconds=_LONG)
    )
    # Several cadences pass while the run is held.
    await asyncio.sleep(0.05)
    ticks = runner.started
    await asyncio.sleep(0.05)
    runner.release.set()
    async with asyncio.timeout(5):
        await drain
    await asyncio.sleep(0.05)

    assert (runner.started, runner.finished) == (ticks, 1)


async def test_a_drain_lets_the_run_in_flight_finish(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    runner = _Runner(hold=True)
    loop, stopping = _start(runner, tick_seconds=0.01)
    await asyncio.wait_for(runner.in_run.wait(), 5)

    drain = asyncio.create_task(
        drain_schedule_loop(loop, stopping, drain_seconds=_LONG)
    )
    await asyncio.sleep(0.05)
    assert not drain.done()
    runner.release.set()
    async with asyncio.timeout(5):
        await drain

    assert (runner.finished, runner.cancelled) == (1, 0)
    assert [level for level, _ in _drain_lines(caplog)] == [logging.INFO] * 2


async def test_a_drain_that_runs_out_cancels_the_run_in_flight(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    runner = _Runner(hold=True)
    loop, stopping = _start(runner, tick_seconds=0.01)
    await asyncio.wait_for(runner.in_run.wait(), 5)

    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=0.05)

    assert loop.cancelled()
    assert (runner.finished, runner.cancelled) == (0, 1)
    assert [level for level, _ in _drain_lines(caplog)] == [
        logging.INFO,
        logging.WARNING,
    ]
