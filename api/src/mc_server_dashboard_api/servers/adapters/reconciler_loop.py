"""Lifespan driver for the periodic divergence reconciler.

Runs :class:`RunReconcilerTick` on a fixed cadence as an asyncio task on the
FastAPI event loop, mirroring the snapshot and schedule loops. Kept out of the
application layer (pure orchestration / timing, not a use case) and free of any
HTTP type.

The loop's resolution is ``tick_seconds``: it wakes that often and lets the
reconciler decide which servers are diverged and due to act on. A failure inside
one tick is logged and the loop continues — one bad tick must not stop the
reconciler for the whole fleet. Cancelling the task (on shutdown) ends the loop
cleanly.

Before the first tick the loop runs :class:`ResetUnverifiableObservedStates` once: the
reconciler must not act on the stale observed cache before that reset has succeeded. A
failed reset is logged and retried on the next iteration, and the tick is skipped until
it succeeds.
"""

from __future__ import annotations

import logging
import time

from mc_server_dashboard_api.core.adapters.metrics import (
    reconciler_last_success_timestamp_seconds,
    reconciler_ticks_total,
)
from mc_server_dashboard_api.core.adapters.periodic_runner import run_periodic
from mc_server_dashboard_api.servers.application.reconciler import RunReconcilerTick
from mc_server_dashboard_api.servers.application.startup_reset import (
    ResetUnverifiableObservedStates,
)
from mc_server_dashboard_api.servers.application.warn_missing_ports import (
    WarnLegacyMissingPorts,
)

_LOG = logging.getLogger(__name__)


async def run_reconciler_loop(
    reconciler: RunReconcilerTick,
    *,
    reset: ResetUnverifiableObservedStates,
    warn_missing_ports: WarnLegacyMissingPorts,
    tick_seconds: float,
) -> None:
    """Run ``reconciler.tick()`` every ``tick_seconds`` until cancelled.

    The one-time ``reset`` runs as the first action and gates ticking: until it succeeds
    the loop retries it each iteration and skips the tick, so the reconciler never acts
    on the stale observed cache.

    After the reset succeeds, the one-time ``warn_missing_ports`` runs: a read-only WARN
    listing servers with no tracked game port so an operator can backfill them. It is
    informational and failure-tolerant — its own failure is logged and never gates
    ticking, and it is retried on the next iteration until it succeeds once.
    """

    reset_done = False
    warned_ports = False

    async def run_tick() -> None:
        nonlocal reset_done, warned_ports

        if not reset_done:
            await reset()
            reset_done = True
        if not warned_ports:
            try:
                await warn_missing_ports()
            except Exception:  # noqa: BLE001 - informational; never gate ticking
                _LOG.warning(
                    "startup legacy-port check failed; will retry next iteration",
                    exc_info=True,
                )
            else:
                warned_ports = True
        # Count the tick attempt and stamp the last clean tick, so an operator can alert
        # on a stalled reconciler via /metrics.
        reconciler_ticks_total.inc()
        await reconciler.tick()
        reconciler_last_success_timestamp_seconds.set(time.time())

    def on_error() -> None:
        if reset_done:
            _LOG.exception("reconciler tick failed; continuing")
        else:
            _LOG.warning(
                "startup observed-state reset failed; skipping tick, "
                "will retry next iteration",
                exc_info=True,
            )

    await run_periodic(
        run_tick,
        tick_seconds=tick_seconds,
        on_error=on_error,
        first_pass="immediately",
    )
