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

    async def __call__(self) -> int:
        async with self.uow as uow:
            count = await uow.servers.reset_unverifiable_observed_states(
                self.clock.now()
            )
            await uow.commit()
        if count:
            _LOG.info(
                "reset unverifiable observed state on startup",
                extra={"count": count},
            )
        return count
