"""Lifespan driver for the periodic ``login_attempt`` prune (SECURITY.md 3).

Not gated on the control plane: it needs only the database, and the table must
stay bounded with the control plane disabled. A failure inside one tick is logged
and the loop continues. Cancelling the task (on shutdown) ends the loop.
"""

from __future__ import annotations

import logging

from mc_server_dashboard_api.core.adapters.periodic_runner import run_periodic
from mc_server_dashboard_api.identity.application.prune_login_attempts import (
    PruneLoginAttempts,
)

_LOG = logging.getLogger(__name__)


async def run_prune_login_attempts_loop(
    pruner: PruneLoginAttempts, *, tick_seconds: float
) -> None:
    """Run ``pruner.tick()`` every ``tick_seconds`` until cancelled."""

    await run_periodic(
        pruner.tick,
        tick_seconds=tick_seconds,
        on_error=lambda: _LOG.exception("login_attempt prune tick failed; continuing"),
    )
