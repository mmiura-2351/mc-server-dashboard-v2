"""ListSessions use case: the caller's active refresh-token sessions (issue #387).

A session is a rotation chain, the tokens one sign-in's rotations produced, and
its id is the chain's (issue #4829). The use case reads the caller's own active
(unrevoked, unexpired) refresh tokens and returns each chain once, as its newest
active token: a grace-window reuse leaves a chain two active tokens, and a
user's pre-0040 sign-ins share one legacy chain. Read-only: it opens the unit of
work, queries, and never commits. Only safe metadata leaves the domain (the
chain id, issued_at, expires_at); the token hash never does.
"""

from __future__ import annotations

from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.clock import Clock
from mc_server_dashboard_api.identity.domain.entities import RefreshToken
from mc_server_dashboard_api.identity.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.identity.domain.value_objects import (
    RotationChainId,
    UserId,
)


@dataclass(frozen=True)
class ListSessions:
    """List the caller's active sessions, one token per rotation chain."""

    uow: UnitOfWork
    clock: Clock

    async def __call__(self, *, user_id: UserId) -> list[RefreshToken]:
        now = self.clock.now()
        async with self.uow:
            tokens = await self.uow.refresh_tokens.list_active_for_user(
                user_id, now=now
            )
        # Newest-first, so a chain's first token is its newest active one.
        sessions: dict[RotationChainId, RefreshToken] = {}
        for token in tokens:
            sessions.setdefault(token.chain_id, token)
        return list(sessions.values())
