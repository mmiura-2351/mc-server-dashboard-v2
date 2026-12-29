"""Periodic ``login_attempt`` pruning, independent of login events (Section 3).

The prune in the login use case runs only when a login succeeds, so a
*failures-only* attack would grow the ``login_attempt`` table without bound. The
edge runs :meth:`PruneLoginAttempts.tick` on a fixed cadence to close that gap,
with the bound the on-success prune uses
(:func:`~..domain.brute_force.prune_horizon`).
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.brute_force import (
    BruteForceConfig,
    prune_horizon,
)
from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.login_attempt_store import (
    LoginAttemptStore,
)
from mc_server_dashboard_api.identity.domain.registration import RegistrationConfig


@dataclass(frozen=True)
class PruneLoginAttempts:
    """Delete ``login_attempt`` rows past the longest sliding window, on demand."""

    attempts: LoginAttemptStore
    brute_force: BruteForceConfig
    clock: Clock
    registration: RegistrationConfig | None = None

    async def tick(self) -> None:
        """Prune attempts older than ``now - prune_horizon`` (one cadence tick)."""

        now = self.clock.now()
        await self.attempts.prune_attempts(
            older_than=now - prune_horizon(self.brute_force, self.registration)
        )
