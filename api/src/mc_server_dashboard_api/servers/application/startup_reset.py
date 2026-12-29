"""Startup observed-state reset.

The observed-state column is a cache of Worker reports, which the API marks
``unknown`` when it sees a Worker go away. A restart of the whole stack ends the
API before it can see that, so a row can stay desired and observed ``running``,
still assigned, with no live instance. The reconciler would read it as converged.

:class:`ResetUnverifiableObservedStates` runs before the reconciler's first tick
and marks every assigned server whose observed state is in flight (``starting``,
``running``, ``stopping``, ``restarting``) as ``unknown``. The assignment stays,
so the reconciler can converge the row from what the Worker then reports.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork

_LOG = logging.getLogger(__name__)


@dataclass
class ResetUnverifiableObservedStates:
    """Invalidate the stale observed-state cache for assigned, in-flight servers."""

    uow: UnitOfWork
    clock: Clock
    # When the reset ran, or ``None`` until it has. A server that still reads
    # ``unknown`` as of then or earlier has not been reported since the API started.
    reset_at: dt.datetime | None = None

    async def __call__(self) -> int:
        now = self.clock.now()
        async with self.uow as uow:
            count = await uow.servers.reset_unverifiable_observed_states(now)
            await uow.commit()
        self.reset_at = now
        if count:
            _LOG.info(
                "reset unverifiable observed state on startup",
                extra={"count": count},
            )
        return count
