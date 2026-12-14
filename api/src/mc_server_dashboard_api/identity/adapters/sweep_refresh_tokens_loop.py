"""Lifespan driver for the periodic ``refresh_token`` expiry sweep (#4829).

Runs :meth:`SweepRefreshTokens.tick` on a fixed cadence as an asyncio task on
the FastAPI event loop, mirroring the ``login_attempt`` prune loop. Kept out of
the application layer (pure orchestration / timing, no use-case logic, no HTTP
type).

Like that loop it is **not** gated on the control plane: it needs only the
database, so it runs on every API process. A failure inside one tick is logged
and the loop continues. Cancelling the task (on shutdown) ends the loop cleanly.
"""

from __future__ import annotations

import logging

from mc_server_dashboard_api.core.adapters.periodic_runner import run_periodic
from mc_server_dashboard_api.identity.application.sweep_refresh_tokens import (
    SweepRefreshTokens,
)

_LOG = logging.getLogger(__name__)


async def run_sweep_refresh_tokens_loop(
    sweeper: SweepRefreshTokens, *, tick_seconds: float
) -> None:
    """Run ``sweeper.tick()`` every ``tick_seconds`` until cancelled."""

    await run_periodic(
        sweeper.tick,
        tick_seconds=tick_seconds,
        on_error=lambda: _LOG.exception("refresh_token sweep tick failed; continuing"),
    )
