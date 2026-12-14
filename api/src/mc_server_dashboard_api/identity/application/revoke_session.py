"""RevokeSession use case: revoke one of the caller's sessions (issue #387).

Revokes a single refresh-token session the caller owns, stamping
``revoked_reason = 'user_revoked'`` so the revoked token is never graced in the
reuse window. The session id is its rotation chain's id (issue #4829), and the
whole chain is ended under the caller's session lock: a refresh since the
listing, or one rotating now, extends the session in a successor that ends with
it (issue #3254). The revoke is scoped to the caller's id. A session id owned by
another user, an unknown id, or a session with no active token left is a miss:
the use case returns ``False`` and the edge maps that to 404, leaking neither
existence nor ownership. A miss still revokes the caller's own rows of that
chain, as a hit does, so a refresh waiting on the session lock finds the
session ended (issue #4829); another user's rows are never touched.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import REVOKED_USER
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import (
    RotationChainId,
    UserId,
)


@dataclass(frozen=True)
class RevokeSession:
    """Revoke one refresh-token session the caller owns."""

    uow: UnitOfWork
    clock: Clock

    async def __call__(self, *, user_id: UserId, session_id: RotationChainId) -> bool:
        async with self.uow:
            revoked = await self.uow.refresh_tokens.revoke_by_id(
                session_id,
                user_id,
                revoked_at=self.clock.now(),
                reason=REVOKED_USER,
            )
            await self.uow.commit()
        return revoked
