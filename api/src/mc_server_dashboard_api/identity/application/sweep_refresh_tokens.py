"""Periodic deletion of expired ``refresh_token`` rows (issue #4829).

Every refresh inserts a row and only revokes the one it replaces, so without a
sweep the table grows by a row per refresh for as long as the deployment runs.
A token past its ``expires_at`` names no session on any endpoint (see
:meth:`RefreshTokenRepository.delete_expired`), so deleting it changes no
answer. The edge runs :meth:`SweepRefreshTokens.tick` on a fixed cadence as a
lifespan task (the established loop pattern).
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork

# The most rows one statement deletes, so a backlog is worked off in short
# transactions rather than one long one.
_BATCH_SIZE = 10_000


@dataclass(frozen=True)
class SweepRefreshTokens:
    """Delete the refresh tokens past their ``expires_at``, on demand."""

    uow: UnitOfWork
    clock: Clock
    batch_size: int = _BATCH_SIZE

    async def tick(self) -> int:
        """Delete every token expired at the tick's start; return how many.

        Each batch commits in its own transaction, and the tick stops at the
        first batch that comes back short. A row another transaction held is
        skipped and left for a later tick.
        """

        now = self.clock.now()
        total = 0
        while True:
            async with self.uow:
                deleted = await self.uow.refresh_tokens.delete_expired(
                    now=now, limit=self.batch_size
                )
                await self.uow.commit()
            total += deleted
            if deleted < self.batch_size:
                return total
